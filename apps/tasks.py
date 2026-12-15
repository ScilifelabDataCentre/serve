import json
import re
import subprocess
from datetime import date, timedelta
from typing import Any

import yaml
from celery import shared_task
from django.apps import apps
from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import connection, transaction
from django.db.models import Q
from django.template.loader import render_to_string
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from api.services.matomo import fetch_daily_app_stats
from apps.app_registry import APP_REGISTRY
from apps.background_tasks.utils import select_latest_task_records
from apps.constants import AppActionOrigin
from apps.environment_variables import (
    ENVIRONMENT_APP_SLUGS,
    validate_project_environment,
)
from apps.gpu import instance_holds_gpu
from apps.helpers import (
    generate_helm_install_command,
    get_merged_k8s_values,
    release_subdomain_after_delete,
)
from common.tasks import send_email_task
from studio.celery import app
from studio.utils import get_logger

from .models import (
    AppDailyStats,
    BaseAppInstance,
    FilemanagerInstance,
    K8sUserAppStatus,
)

logger = get_logger(__name__)

CHART_REGEX = re.compile(r"^(?P<chart>.+):(?P<version>.+)$")
WORKLOAD_KINDS = frozenset({"Deployment", "StatefulSet", "DaemonSet"})
# These charts create no pods, so there is never any readiness to wait for.
POD_LESS_APP_SLUGS = frozenset({"volumeK8s", "netpolicy"})
# A deploy that has not become ready within this window is not going to.
RECONCILE_MAX_AGE = timezone.timedelta(minutes=15)
DEPLOY_RESOURCE_MAX_RETRIES = 3
DEPLOY_RESOURCE_RETRY_BASE_SECONDS = 10
DEPLOY_RESOURCE_RETRY_MAX_SECONDS = 30

HELM_RELEASE_NOT_FOUND_MARKERS = ("release: not found", "release not loaded")


class MissingSerializedInstanceError(ValueError):
    """Raised when a serialized model/pk cannot be resolved from the database."""

    def __init__(self, model: str, pk: int, base_instance_exists: bool):
        self.model = model
        self.pk = pk
        self.base_instance_exists = base_instance_exists
        super().__init__(
            f"No instance found for model {model} with pk {pk} (base_instance_exists={base_instance_exists})"
        )


def _build_background_task_error_result(
    error: Exception,
    *,
    stage: str,
    traceback_text: str | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
    should_retry: bool | None = None,
) -> dict[str, Any]:
    result = {
        "success": False,
        "error": {
            "type": type(error).__name__,
            "module": type(error).__module__,
            "message": str(error),
            "stage": stage,
        },
    }

    if traceback_text:
        result["error"]["traceback"] = traceback_text
    if retry_count is not None:
        result["error"]["retry_count"] = retry_count
    if max_retries is not None:
        result["error"]["max_retries"] = max_retries
    if should_retry is not None:
        result["error"]["should_retry"] = should_retry

    ui_error = getattr(error, "ui_error", None)
    if ui_error:
        result["ui_error"] = ui_error
        result["error"]["ui_error"] = ui_error

    return result


def should_retry_deploy(app_slug: str | None, retries: int, max_retries: int) -> bool:
    """Whether a failed deploy of this app type is worth retrying."""
    if app_slug in POD_LESS_APP_SLUGS:
        return False

    return retries < max_retries


def _retry_countdown(current_retries: int) -> int:
    return min(DEPLOY_RESOURCE_RETRY_BASE_SECONDS * (2**current_retries), DEPLOY_RESOURCE_RETRY_MAX_SECONDS)


def _is_helm_release_not_found(error: str | None) -> bool:
    """Whether a helm error only means that the release does not exist."""
    if not error:
        return False

    lowered = error.lower()
    return any(marker in lowered for marker in HELM_RELEASE_NOT_FOUND_MARKERS)


@app.task
def delete_old_objects():
    """
    Execution of this function is considered a System-initiated action, hence action=SystemDeleting
    and initiated_by=SYSTEM.

    This function retrieves the old apps based on the given threshold, category, and model class.
    It then iterates through the subclasses of BaseAppInstance and deletes the old apps
    for both the "Develop" and "Manage files" categories.
    Develop apps are deleted after DEVELOP_APP_MAX_AGE_DAYS days, except apps holding a GPU,
    which are deleted already after GPU_DEVELOP_APP_MAX_AGE_DAYS day(s).
    It skips app instances with action set to SystemDeleting.
    TODO: Make app categories and their corresponding thresholds variables in settings.py.
    """

    def get_threshold(threshold):
        return timezone.now() - timezone.timedelta(days=threshold)

    seen_models = set()
    seen_instances = set()

    def enqueue_delete(app_) -> None:
        instance_key = (app_._meta.label_lower, app_.pk)
        if instance_key in seen_instances:
            return
        seen_instances.add(instance_key)
        previous_latest_user_action = app_.latest_user_action
        previous_deleted_on = app_.deleted_on
        serialized_instance = {"model": app_._meta.label_lower, "pk": app_.pk}

        app_.latest_user_action = "SystemDeleting"
        app_.deleted_on = timezone.now()
        app_.save(update_fields=["latest_user_action", "deleted_on"])

        try:
            delete_resource.delay(serialized_instance, AppActionOrigin.SYSTEM.value, release_subdomain=True)
        except Exception:
            app_.latest_user_action = previous_latest_user_action
            app_.deleted_on = previous_deleted_on
            app_.save(update_fields=["latest_user_action", "deleted_on"])
            raise

    # Handle deletion of apps in the "Develop" category
    for orm_model in APP_REGISTRY.iter_orm_models():
        if orm_model in seen_models:
            continue
        seen_models.add(orm_model)
        old_develop_apps = (
            orm_model.objects.filter(
                created_on__lt=get_threshold(settings.GPU_DEVELOP_APP_MAX_AGE_DAYS), app__category__name="Develop"
            )
            .exclude(latest_user_action__in=["Deleting", "SystemDeleting"])
            .exclude(app__slug="mlflow")
            .select_related("app", "flavor")
            .order_by("created_on", "pk")
        )

        for app_ in old_develop_apps:
            if instance_holds_gpu(app_) or app_.created_on < get_threshold(settings.DEVELOP_APP_MAX_AGE_DAYS):
                enqueue_delete(app_)

    # Handle deletion of non persistent file managers
    old_file_managers = (
        FilemanagerInstance.objects.filter(
            created_on__lt=get_threshold(settings.FILEMANAGER_MAX_AGE_DAYS), persistent=False
        )
        .exclude(latest_user_action__in=["Deleting", "SystemDeleting"])
        .order_by("created_on", "pk")
    )

    for app_ in old_file_managers:
        enqueue_delete(app_)


@app.task
def clean_up_apps_in_database():
    """
    This task retrieves apps that have been deleted (i.e. got action 'Deleting') over a \
    specified amount of days ago and removes them from the database.
    TODO: Make apps_clean_up_threshold_days a variable in settings.py.
    """

    apps_clean_up_threshold_days = 425
    logger.info(f"Running task clean_up_apps_in_database to remove all apps that have been deleted more than \
                {apps_clean_up_threshold_days} days ago.")

    for orm_model in APP_REGISTRY.iter_orm_models():
        apps_to_be_cleaned_up = orm_model.objects.filter(
            deleted_on__lt=timezone.now() - timezone.timedelta(days=apps_clean_up_threshold_days),
            latest_user_action__in=["Deleting", "SystemDeleting"],
        )

        if apps_to_be_cleaned_up:
            logger.info(
                f"Removing {len(apps_to_be_cleaned_up)} {apps_to_be_cleaned_up[0].app.name} app(s) from the database."
            )
            for app_ in apps_to_be_cleaned_up:
                app_.delete()


def helm_install(release_name, chart, namespace="default", values_file=None, version=None):
    """
    Run a Helm install command.

    Args:
    release_name (str): Name of the Helm release.
    chart (str): Helm chart to install.
    namespace (str): Kubernetes namespace to deploy to.
    values_file (str, optional): Path to values file.
    version (str, optional): Chart version.

    Returns:
    tuple: Output message and any errors from the Helm command.
    """
    # Generate command using shared helper function
    command = generate_helm_install_command(
        release_name=release_name,
        chart=chart,
        namespace=namespace,
        values_file=values_file,
        version=version,
    )

    logger.debug(f"Running Helm command: {command}")
    # Execute the command
    try:
        result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


@shared_task
def helm_delete(release_name: str, namespace: str = "default") -> tuple[str | None, str | None]:
    """
    Executes a Helm delete command.
    """
    command = f"helm uninstall {release_name} --namespace {namespace} --wait"
    # Execute the command
    try:
        result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


@shared_task
def helm_template(
    chart: str, values_file: str, namespace: str = "default", version: str = None
) -> tuple[str | None, str | None]:
    """
    Executes a Helm template command.
    """
    command = f"helm template tmp-release-name {chart} -f {values_file} --namespace {namespace}"

    # Append version if deploying via ghcr
    if version:
        command += f" --version {version} --repository-cache /app/charts/.cache/helm/repository"

    # Execute the command
    try:
        result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


@shared_task
def helm_lint(chart: str, values_file: str, namespace: str) -> tuple[str | None, str | None]:
    """
    Executes a Helm lint command.
    """
    command = f"helm lint {chart} -f {values_file} --namespace {namespace}"
    # Execute the command
    try:
        result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


@shared_task
def _kubectl_apply_dry(deployment_file: str, target_strategy: str = "client") -> tuple[str | None, str | None]:
    """
    Executes a kubectl apply --dry-run command.
    NOTE: This does not appear to be working, but kept for continued testing.
    """
    command = f"kubectl apply --dry-run={target_strategy} -f {deployment_file}"
    # Execute the command
    try:
        result = subprocess.check_output(command, shell=True)
        # result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


def get_manifest_yaml(release_name: str, namespace: str = "default") -> tuple[str | None, str | None]:
    command = f"helm get manifest {release_name} --namespace {namespace}"
    # Execute the command
    logger.debug(f"Executing command: {command}")
    try:
        result = subprocess.run(command.split(" "), check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as e:
        return e.stdout, e.stderr


def _workload_readiness(item: dict, kind: str) -> tuple[str, int, int]:
    """
    Return (reference, ready_replicas, desired_replicas) for one workload object.

    kind comes from the helm resource key ("v1/Deployment").
    """
    kind = kind.lower()
    metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
    name = metadata.get("name") or "unknown"
    status = item.get("status") if isinstance(item.get("status"), dict) else {}
    spec = item.get("spec") if isinstance(item.get("spec"), dict) else {}

    if kind == "daemonset":
        # DaemonSets have no spec.replicas, the scheduler decides the desired count.
        desired = int(status.get("desiredNumberScheduled") or 0)
        ready = int(status.get("numberReady") or 0)
    else:
        # spec.replicas defaults to 1 when omitted.
        replicas = spec.get("replicas")
        desired = 1 if replicas is None else int(replicas)
        ready = int(status.get("readyReplicas") or 0)

    return f"{kind}/{name}", ready, desired


def get_release_readiness(release_name: str, namespace: str = "default") -> tuple[dict | None, str | None]:
    """
    Determine whether every workload of a Helm release is ready.

    Returns ({"all_ready": bool, "workloads": {ref: {"ready": int, "desired": int}}}, None)
    or (None, error).
    """
    command = [
        "helm",
        "status",
        release_name,
        "--namespace",
        namespace,
        "--show-resources",
        "-o",
        "json",
    ]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True)
    except subprocess.CalledProcessError as exc:
        return None, exc.stderr or f"helm status failed for release {release_name}"

    try:
        payload = json.loads(result.stdout or "{}")
    except json.JSONDecodeError as exc:
        return None, f"Failed to parse helm status output for release {release_name}: {exc}"

    info = payload.get("info") if isinstance(payload.get("info"), dict) else {}
    resources = info.get("resources") if isinstance(info.get("resources"), dict) else {}

    workloads: dict[str, dict[str, int]] = {}
    all_ready = True
    for group, items in resources.items():
        if "(related)" in group:
            continue
        kind = group.rsplit("/", 1)[-1]
        if kind not in WORKLOAD_KINDS or not isinstance(items, list):
            continue

        for item in items:
            if not isinstance(item, dict):
                continue
            ref, ready, desired = _workload_readiness(item, kind=kind)
            workloads[ref] = {"ready": ready, "desired": desired}
            if ready < desired:
                all_ready = False

    return {"all_ready": all_ready and bool(workloads), "workloads": workloads}, None


def _kubectl_rollout_restart(release_name: str, namespace: str = "default") -> tuple[str | None, str | None]:
    """Restart the rollout-capable workloads managed by a Helm release."""
    manifest, error = get_manifest_yaml(release_name, namespace)
    if error:
        return manifest, error

    try:
        documents = yaml.safe_load_all(manifest or "")
        resources = []
        for document in documents:
            if not isinstance(document, dict) or document.get("kind") not in WORKLOAD_KINDS:
                continue

            metadata = document.get("metadata")
            name = metadata.get("name") if isinstance(metadata, dict) else None
            if name:
                resources.append(f"{document['kind'].lower()}/{name}")
    except yaml.YAMLError as exc:
        return None, f"Failed to parse Helm manifest for release {release_name}: {exc}"

    resources = list(dict.fromkeys(resources))
    if not resources:
        return f"No restartable workloads found for Helm release {release_name}.", None

    command = ["kubectl", "rollout", "restart", *resources, "--namespace", namespace]
    try:
        result = subprocess.run(command, check=True, text=True, capture_output=True)
        return result.stdout, None
    except subprocess.CalledProcessError as exc:
        return exc.stdout, exc.stderr


@shared_task(bind=True, max_retries=DEPLOY_RESOURCE_MAX_RETRIES)
def deploy_resource(self, serialized_instance, force_redeploy: bool = False):
    model = serialized_instance.get("model") if isinstance(serialized_instance, dict) else None
    pk = serialized_instance.get("pk") if isinstance(serialized_instance, dict) else None
    task_id = getattr(self.request, "id", None)

    logger.info(
        "deploy_resource.start task_id=%s model=%s pk=%s retry=%s force_redeploy=%s",
        task_id,
        model,
        pk,
        self.request.retries,
        force_redeploy,
    )

    try:
        instance: BaseAppInstance = deserialize(serialized_instance)
    except MissingSerializedInstanceError as exc:
        retries = self.request.retries
        if retries < self.max_retries:
            countdown = _retry_countdown(retries)
            logger.warning(
                "deploy_resource.missing_instance_retry task_id=%s model=%s pk=%s retry=%s/%s "
                "countdown=%ss base_instance_exists=%s",
                task_id,
                exc.model,
                exc.pk,
                retries + 1,
                self.max_retries,
                countdown,
                exc.base_instance_exists,
            )
            raise self.retry(exc=exc, countdown=countdown)

        logger.error(
            "deploy_resource.missing_instance_exhausted task_id=%s model=%s pk=%s retries=%s "
            "base_instance_exists=%s",
            task_id,
            exc.model,
            exc.pk,
            retries,
            exc.base_instance_exists,
        )
        raise

    logger.info(
        "deploy_resource.instance_resolved task_id=%s model=%s pk=%s instance_id=%s app_slug=%s",
        task_id,
        model,
        pk,
        instance.pk,
        instance.app.slug,
    )

    deleted_on = getattr(instance, "deleted_on", None)
    if instance.latest_user_action in {"Deleting", "SystemDeleting"} or deleted_on is not None:
        logger.info(
            "deploy_resource.skip_deleting task_id=%s instance_id=%s latest_user_action=%s deleted_on=%s",
            task_id,
            instance.pk,
            instance.latest_user_action,
            deleted_on,
        )
        return

    if instance.app.slug in ENVIRONMENT_APP_SLUGS:
        validate_project_environment(
            instance.environment_variables,
            instance.project_id,
            is_shiny=instance.app.slug in {"shinyapp", "shinyproxyapp"},
            secret_imports=instance.environment_secret_imports,
        )
    values = get_merged_k8s_values(instance, ensure_up_to_date=True)
    release = values["subdomain"]
    chart: str = instance.chart
    if "ghcr" in instance.chart:
        version = instance.chart.split(":")[-1]
        chart = "oci://" + instance.chart.split(":")[0]
    elif chart.startswith("oci://"):
        match = CHART_REGEX.match(chart)
        if match:
            chart = match.group("chart")
            version = match.group("version")
    else:
        version = None
        chart = instance.chart

    # Use a KubernetesDeploymentManifest to manage the manifest validation and files
    from apps.types_.kubernetes_deployment_manifest import KubernetesDeploymentManifest

    kdm = KubernetesDeploymentManifest()

    # Save helm values file for internal reference

    values_file, _ = kdm.get_filepaths()
    with open(values_file, "w") as f:
        f.write(yaml.dump(values))

    valid_deployment = True
    deployment_file = None

    # In development, also generate and validate the k8s deployment manifest
    if settings.DEBUG:
        logger.debug(f"Generating and validating k8s deployment yaml for release {release} before deployment.")

        output, error = kdm.generate_manifest_yaml_from_template(
            chart, values_file, values["namespace"], version, save_to_file=True
        )

        _, deployment_file = kdm.get_filepaths()

        # Validate the manifest yaml documents
        is_valid, validation_output, _ = kdm.validate_manifest(output)

        if is_valid:
            logger.debug(f"The deployment manifest file is valid for release {release}")

            # Also validate the kubernetes-pod-patches section
            kpp_data = kdm.extract_kubernetes_pod_patches_from_manifest(output)

            if kpp_data:
                is_valid, message, _ = kdm.validate_kubernetes_pod_patches_yaml(kpp_data)

                if not is_valid:
                    logger.debug(f"The kubernetes-pod-patches section is invalid for release {release}. {message}")
                    valid_deployment = False
        else:
            valid_deployment = False

        if not valid_deployment:
            logger.warning(f"The deployment manifest file is INVALID for release {release}. {validation_output}")

    logger.info(
        "deploy_resource.helm_install_start task_id=%s instance_id=%s release=%s namespace=%s chart=%s version=%s",
        task_id,
        instance.pk,
        release,
        values["namespace"],
        chart,
        version,
    )

    # Release the pooled DB connection for the duration of the helm subprocess.
    # Django reconnects on the next ORM access (the status writes below).
    if not connection.in_atomic_block:
        connection.close()

    # Install the app using Helm install
    output, error = helm_install(release, chart, values["namespace"], values_file, version)
    success = not error

    if not success:
        retries = self.request.retries
        logger.warning(
            "deploy_resource.helm_install_failed task_id=%s instance_id=%s retry=%s/%s release=%s stderr=%s",
            task_id,
            instance.pk,
            retries,
            self.max_retries,
            release,
            error,
        )
        if should_retry_deploy(instance.app.slug, retries, self.max_retries):
            countdown = _retry_countdown(retries)
            logger.info(
                "deploy_resource.helm_install_retry task_id=%s instance_id=%s retry=%s/%s countdown=%ss",
                task_id,
                instance.pk,
                retries + 1,
                self.max_retries,
                countdown,
            )
            raise self.retry(exc=RuntimeError(error or "Helm install failed"), countdown=countdown)

        if instance.app.slug in POD_LESS_APP_SLUGS:
            logger.info(
                "deploy_resource.helm_install_not_retried task_id=%s instance_id=%s app_slug=%s",
                task_id,
                instance.pk,
                instance.app.slug,
            )

    logger.info(
        "deploy_resource.helm_install_done task_id=%s instance_id=%s success=%s release=%s",
        task_id,
        instance.pk,
        success,
        release,
    )

    restart_output = None
    restart_error = None
    if success and force_redeploy:
        restart_output, restart_error = _kubectl_rollout_restart(release, values["namespace"])
        success = not restart_error
        logger.info(
            "deploy_resource.rollout_restart_done task_id=%s instance_id=%s success=%s release=%s stderr=%s",
            task_id,
            instance.pk,
            success,
            release,
            restart_error,
        )

        if restart_error and self.request.retries < self.max_retries:
            countdown = _retry_countdown(self.request.retries)
            logger.warning(
                "deploy_resource.rollout_restart_retry task_id=%s instance_id=%s retry=%s/%s countdown=%ss",
                task_id,
                instance.pk,
                self.request.retries + 1,
                self.max_retries,
                countdown,
            )
            raise self.retry(exc=RuntimeError(restart_error), countdown=countdown)

    if restart_error:
        error = restart_error

    helm_info = {
        "success": success,
        "info": {"stdout": output, "stderr": error},
        "completed_at": timezone.now().isoformat(),
    }
    if force_redeploy:
        helm_info["restart"] = {"stdout": restart_output, "stderr": restart_error}

    instance.info = {**(instance.info or {}), "helm": helm_info}
    # instance.app_status.status = "Created" if success else "Failed"

    # Only update the info field to avoid overriding other modified fields elsewhere
    instance.save(update_fields=["info"])
    logger.info("deploy_resource.info_saved task_id=%s instance_id=%s success=%s", task_id, instance.pk, success)

    # In development, also generate and validate the k8s deployment manifest
    if settings.DEBUG:
        # Previously, we generated and validated the deployment after creation
        # output, error = get_manifest_yaml(release)
        pass

    if not settings.DEBUG and valid_deployment:
        # If valid, then delete both the values and deployment files (if exists)
        subprocess.run(["rm", "-f", values_file])
        if deployment_file:
            subprocess.run(["rm", "-f", deployment_file])

    logger.info(
        "deploy_resource.finish task_id=%s instance_id=%s success=%s valid_deployment=%s",
        task_id,
        instance.pk,
        success,
        valid_deployment,
    )


@shared_task
def delete_resource(serialized_instance, initiated_by_str: str, release_subdomain: bool = False):
    """
    Deletes a cluster resource object.
    For deletes that are initiated by the system itself (such as recurring tasks),
    the field latest_user_action is set to SystemDeleting. Deletes initiated by end users
    are instead handled by views.
    Note that initiated by is needed because this information cannot be determined
    from the latest_user_action as this is sometimes set after the deletion of the resource.

    Parameters:
    - serialized_instance: A serialized version of the app to be deleted.
    - initiated_by_str: A string of enum AppActionOrigin indicating the source of the deletion (user|system).
    - release_subdomain: Set by app deletions so the subdomain becomes available again once
      the release is confirmed gone. Left False by the subdomain change flow, which assigns
      the new subdomain itself.
    """
    logger.info(
        "delete_resource.start model=%s pk=%s initiated_by=%s payload_type=%s",
        serialized_instance.get("model") if isinstance(serialized_instance, dict) else None,
        serialized_instance.get("pk") if isinstance(serialized_instance, dict) else None,
        initiated_by_str,
        type(serialized_instance),
    )

    initiated_by = AppActionOrigin(initiated_by_str)
    assert initiated_by == AppActionOrigin.USER or initiated_by == AppActionOrigin.SYSTEM

    instance = deserialize(serialized_instance)

    # Use merged values for consistency, but don't update since we're deleting
    values = get_merged_k8s_values(instance, ensure_up_to_date=False)

    # Release the pooled DB connection during the helm subprocess;
    # Django reconnects automatically for the status writes below.
    if not connection.in_atomic_block:
        connection.close()

    success = False
    release_missing = False
    if values.get("subdomain") is not None:
        output, error = helm_delete(values["subdomain"], values["namespace"])
        success = not error
        release_missing = bool(error) and _is_helm_release_not_found(error)
    else:
        error_text = f"Subdomain name does not exist. App: {values['name']}, Project: {values['project']['slug']}"
        output, error = error_text, error_text
        logger.error(error_text)

    if success:
        # User actions (Deleting) are now saved by views and helpers.
        # So we do not save any statuses here.
        logger.info(f"Successfully deleted resource type {instance.app.slug}, {values['subdomain']}")
    else:
        # There is no need to save a FailedToDelete status
        # We let the k8s event listener handle this event and together with
        # the instance info we have sufficient troubleshooting information.
        # Note: This can occur if for example the deployment has already been deleted.
        logger.info(f"Failed to delete resource type {instance.app.slug}, {values['subdomain']}, error={error}")

    helm_info = {
        "success": success,
        "info": {"stdout": output, "stderr": error},
        "deleted_at": timezone.now().isoformat(),
    }

    instance.info = {**(instance.info or {}), "helm": helm_info}

    # Note: when we save the app instance object here, we should not overwrite properties
    # with old values, therefore we carefully restrict the updated fields.
    # if instance.app.slug in ("volumeK8s", "netpolicy"):
    if initiated_by == AppActionOrigin.SYSTEM:
        # The delete resource action was initiated by the Serve system.
        # This is a common scenario for "apps" such as volumeK8s, netpolicy, notebooks and file managers.
        instance.latest_user_action = "SystemDeleting"
        instance.deleted_on = timezone.now()
        update_fields = ["latest_user_action", "deleted_on", "info"]
    else:
        update_fields = ["info"]

    released_subdomain = None
    if release_subdomain and (success or release_missing):
        released_subdomain = release_subdomain_after_delete(instance)
        if released_subdomain is not None:
            update_fields.append("subdomain")

    instance.save(update_fields=update_fields)

    if released_subdomain is not None:
        logger.info(
            "delete_resource.subdomain_released instance_id=%s subdomain=%s",
            instance.pk,
            released_subdomain.subdomain,
        )

    return {
        "success": success,
        "release_missing": release_missing,
        "error": None if success else error,
    }


def deserialize(serialized_instance):
    # Check if the input is a dictionary
    if not isinstance(serialized_instance, dict):
        raise ValueError(f"The input must be a dictionary and not {type(serialized_instance)}")

    try:
        model = serialized_instance["model"]
        pk = serialized_instance["pk"]
        app_label, model_name = model.split(".")

        model_class = apps.get_model(app_label, model_name)
        instance = model_class.objects.select_related(
            "app", "project", "subdomain", "flavor", "k8s_user_app_status"
        ).get(pk=pk)
        logger.info("deserialize.resolved model=%s pk=%s concrete_model=%s", model, pk, model_class.__name__)

        return instance
    except (KeyError, ValueError) as e:
        raise ValueError(f"Invalid serialized data format: {e}")
    except ObjectDoesNotExist:
        base_instance_exists = BaseAppInstance.objects.filter(pk=pk).exists()
        raise MissingSerializedInstanceError(model=model, pk=pk, base_instance_exists=base_instance_exists)


def resolve_task_app_instance(task_record):
    """
    Resolve the concrete app instance model for a background task when possible.

    BackgroundTask points to BaseAppInstance, but many task implementations expect
    fields that live on the concrete child model (for example CustomAppInstance).
    Fall back to the base instance if a concrete model cannot be resolved.
    """
    base_instance = task_record.app_instance
    app = getattr(base_instance, "app", None)
    app_slug = getattr(app, "slug", None)
    if not app_slug:
        return base_instance

    model_class = APP_REGISTRY.get_orm_model(app_slug)
    if not model_class:
        return base_instance

    try:
        concrete_instance = model_class.objects.get(pk=task_record.app_instance_id)
        logger.debug(
            "background_task.instance_resolved task=%s app_id=%s concrete_model=%s",
            task_record.task_name,
            task_record.app_instance_id,
            model_class.__name__,
        )
        return concrete_instance
    except ObjectDoesNotExist:
        logger.debug(
            "background_task.instance_fallback task=%s app_id=%s base_model=%s",
            task_record.task_name,
            task_record.app_instance_id,
            type(base_instance).__name__,
        )
        return base_instance


@app.task
def _mark_running_if_ready(instance, source: str) -> bool:
    """
    Set one app to Running if every workload of its release is ready.

    """
    release = instance.subdomain.subdomain
    k8s_values = instance.k8s_values if isinstance(instance.k8s_values, dict) else {}
    namespace = k8s_values.get("namespace") or settings.NAMESPACE

    # Release the pooled DB connection for the duration of the helm subprocess.
    # Django reconnects on the next ORM access.
    if not connection.in_atomic_block:
        connection.close()

    try:
        readiness, error = get_release_readiness(release, namespace)
    except Exception as exc:  # noqa: BLE001
        logger.warning("%s.error release=%s %s", source, release, exc)
        return False

    if error:
        if _is_helm_release_not_found(error):
            # Expected while the release is still in progress.
            logger.debug("%s.no_release release=%s", source, release)
        else:
            logger.warning("%s.read_failed release=%s %s", source, release, error)
        return False

    if not readiness["all_ready"]:
        logger.debug("%s.not_ready release=%s workloads=%s", source, release, readiness["workloads"])
        return False

    with transaction.atomic():
        locked = BaseAppInstance.objects.select_for_update().filter(pk=instance.pk).first()
        if locked is None:
            return False

        status_object = locked.k8s_user_app_status
        if status_object is None:
            status_object = K8sUserAppStatus.objects.create()
            locked.k8s_user_app_status = status_object
            locked.save(update_fields=["k8s_user_app_status"])

        if status_object.status == "Running":
            return False

        status_object.status = "Running"
        status_object.time = timezone.now()
        status_object.info = {"workloads": readiness["workloads"]}
        status_object.save(update_fields=["status", "time", "info"])

    logger.info(
        "%s.marked_running instance_id=%s release=%s workloads=%s",
        source,
        instance.pk,
        release,
        readiness["workloads"],
    )
    return True


@shared_task
def verify_app_running(instance_pk: int):
    """
    Check one app after one of its pods reported Running.

    """
    if not getattr(settings, "POD_STATUS_AGGREGATION_ENABLED", True):
        return

    instance = (
        BaseAppInstance.objects.filter(pk=instance_pk, subdomain__isnull=False)
        .select_related("subdomain", "k8s_user_app_status")
        .first()
    )
    if instance is None:
        logger.debug("verify_app_running.instance_gone instance_id=%s", instance_pk)
        return

    if getattr(instance.k8s_user_app_status, "status", None) == "Running":
        return

    _mark_running_if_ready(instance, source="verify_app_running")


@app.task
def reconcile_app_statuses():
    """
    Task to reconcile app statuses.

    Covers recent deploys, and deployed apps of any age stuck on a recoverable status
    (e.g. after a node restart, when the event listener missed the Running event).
    """
    if not getattr(settings, "POD_STATUS_AGGREGATION_ENABLED", True):
        logger.debug("reconcile_app_statuses.disabled")
        return

    recent_deploys = Q(
        latest_user_action__in=["Creating", "Changing", "Redeploying"],
        updated_on__gte=timezone.now() - RECONCILE_MAX_AGE,
    )
    stuck_deployed_apps = Q(k8s_user_app_status__status__in=["Pending", "ContainerCreating", "PodInitializing"]) & ~Q(
        latest_user_action__in=["Draft", "Deleting", "SystemDeleting"]
    )

    instances = list(
        BaseAppInstance.objects.filter(recent_deploys | stuck_deployed_apps, subdomain__isnull=False)
        .exclude(k8s_user_app_status__status="Running")
        .exclude(app__slug__in=POD_LESS_APP_SLUGS)
        .select_related("subdomain", "k8s_user_app_status")
    )

    for instance in instances:
        _mark_running_if_ready(instance, source="reconcile_app_statuses")


def get_public_app_subdomains() -> list[str]:
    """Subdomains of the apps that are public and not being deleted, the same apps as on the public apps page."""
    subdomains = set()
    # The access field is defined on each app type, not on BaseAppInstance
    for model in APP_REGISTRY.iter_orm_models():
        if hasattr(model, "access"):
            subdomains.update(
                model.objects.filter(access="public", subdomain__isnull=False)
                .exclude(latest_user_action__in=["Deleting", "SystemDeleting"])
                .values_list("subdomain__subdomain", flat=True)
            )
    return sorted(subdomains)


def store_app_daily_stats(day: date, subdomains: list[str] | None = None) -> None:
    """
    Fetch the Matomo stats of each app subdomain for one day and store them.

    Storing a day again replaces its row, so this can be rerun for a past day to fill or correct it.
    An app whose stats cannot be fetched or stored is skipped and keeps the row it had.

    Args:
        day: The day.
        subdomains: The app subdomains. Default: the subdomains of the public apps.
    """
    if not (settings.MATOMO_URL and settings.MATOMO_SITE_ID and settings.MATOMO_TOKEN and settings.MATOMO_APP_DOMAIN):
        logger.warning("Matomo is not configured, so app stats are not fetched.")
        return

    if subdomains is None:
        subdomains = get_public_app_subdomains()

    for subdomain in subdomains:
        try:
            stats = fetch_daily_app_stats(subdomain, day)
            if stats:
                # Invalid data, such as negative numbers, is refused by the database, so nothing is written
                AppDailyStats.objects.update_or_create(subdomain=subdomain, date=day, defaults=stats)
            else:
                # A day without visits has no row
                AppDailyStats.objects.filter(subdomain=subdomain, date=day).delete()
        except Exception as e:
            logger.warning(f"Failed to store Matomo stats of {subdomain} on {day}: {e}")

    logger.info(f"Finished storing Matomo stats on {day} for {len(subdomains)} app subdomains.")


@app.task
def update_app_daily_stats():
    """Store yesterday's Matomo stats of every public app that had visits."""
    store_app_daily_stats(timezone.localdate() - timedelta(days=1))


@app.task
def remind_about_link_only_apps():
    """
    This task goes through the link-only apps (those for which Permission level is set to Link)
    and sends email reminders to their owners when it's time to do that. The day when a reminder needs to be sent
    is set in a database variable associated with this app - first set when the app is first saved
    as a link-only app, then the next date is set by this task at the end.
    TODO: Make the time period until the next reminder a variable in settings.py.
    """

    # Define how to send a reminder
    def send_linkonly_reminder_email(app) -> None:
        html_message = render_to_string(
            "apps/reminder_linkonly.html",
            {
                "app_owner_firstname": app.owner.first_name,
                "app_name": app.name,
                "app_url": app.url,
                "project_url_slug": app.project.slug,
            },
        )
        logger.info("Sending reminder email %s", app.owner.email)
        send_email_task(
            subject="Permission level for your app on SciLifeLab Serve",
            message=(
                f"Dear {app.owner.first_name},\n\n"
                f"Your app {app.name} ({app.url}) is published on SciLifeLab Serve with access only to "
                "those with whom you share the URL of the app (permission level Link).\n\n"
                "This is a reminder that we only allow using the Link permission level "
                "temporarily and in certain cases, such as when your app is under development or your "
                "related journal article is under peer review. Is this still the case?\n\n"
                "Please consider changing the permission level for this app to either Public "
                "(information about the app will become publicly findable) or Project "
                "(only members of your project on SciLifeLab Serve will be able to access the app).\n\n"
                "If you have any questions, feel free to get in touch with us - serve@scilifelab.se."
                "\n\n"
                "Kind regards,\n"
                "SciLifeLab Serve team"
            ),
            html_message=html_message,
            recipient_list=[app.owner.email],
            reply_to=[settings.REPLY_TO_EMAIL],
        )

    # Define how to set the next reminder day
    def set_next_linkonly_reminder_date(app, days_to_next_reminder: int) -> None:
        today = timezone.localdate()
        app.reminder_date_linkonly_privacy = today + timezone.timedelta(days=days_to_next_reminder)
        app.save(update_fields=["reminder_date_linkonly_privacy"])

    # Select the apps for which to send a reminder
    send_reminder_apps = []
    seen_ids: set[int] = set()
    for orm_model in APP_REGISTRY.iter_orm_models():
        # only keep models that have the field reminder_date_linkonly_privacy,
        # this field is added only in the model of the app types for which this is relevant
        field_names = {f.name for f in orm_model._meta.get_fields()}
        if "reminder_date_linkonly_privacy" not in field_names:
            continue
        selected = orm_model.objects.filter(
            access="link",
            reminder_date_linkonly_privacy__lte=timezone.now(),
        ).exclude(latest_user_action__in=["SystemDeleting", "Deleting"])
        for obj in selected:
            if obj.pk in seen_ids:  # need to do this because Shiny apps appear twice
                continue
            seen_ids.add(obj.pk)
            send_reminder_apps.append(obj)

    # Send the reminders, set the next reminder date
    days_to_next_reminder = 90
    for app_ in send_reminder_apps:
        send_linkonly_reminder_email(app_)
        set_next_linkonly_reminder_date(app_, days_to_next_reminder)


# Background Task Orchestration


@shared_task(bind=True)
def execute_single_background_task(
    self,
    *args,
    task_db_id: int | None = None,
    task_kwargs_by_task_name: dict[str, dict[str, Any]] | None = None,
    progress_started_at: str | None = None,
):
    """
    Execute a single background task.

    When used in a chain, Celery passes the previous task's result as the first
    positional argument; we accept that and use the last positional (or task_db_id
    kwarg) as the actual task record id.

    Args:
        *args: When first in chain, (task_db_id,). When chained, (previous_result, task_db_id).
        task_db_id: ID of the BackgroundTask model instance (optional if passed via args).
        task_kwargs_by_task_name: Optional mapping of task_name -> kwargs dict passed to
            validate_inputs/execute for that specific task.
        progress_started_at: ISO timestamp forwarded to the task as ``_task_started_at``.
    """
    from apps.background_tasks.registry import TASK_REGISTRY
    from apps.models import BackgroundTask

    if task_db_id is not None:
        pass
    elif len(args) == 1:
        task_db_id = args[0]
    elif len(args) >= 2:
        task_db_id = args[-1]
    else:
        logger.error("execute_single_background_task called without task_db_id")
        return {"success": False, "error": "task_db_id required"}

    try:
        task_record = BackgroundTask.objects.get(id=task_db_id)
    except BackgroundTask.DoesNotExist:
        logger.error(f"BackgroundTask {task_db_id} not found")
        return {"success": False, "error": "Task record not found"}

    # Idempotency / duplicate delivery guard: don't re-run terminal or in-flight rows.
    if task_record.status in ("running", "success", "failed"):
        logger.info(
            "Skipping execution for BackgroundTask %s (%s) with status=%s",
            task_record.id,
            task_record.task_name,
            task_record.status,
        )
        return {
            "success": task_record.status == "success",
            "skipped": True,
            "status": task_record.status,
            "task_id": task_record.id,
            "task_name": task_record.task_name,
        }

    # Mark as running
    task_record.mark_as_running(celery_task_id=self.request.id)

    # Get the task class
    task_class = TASK_REGISTRY.get_task_class(task_record.task_name)
    if not task_class:
        error_msg = f"Task '{task_record.task_name}' not found in registry"
        logger.error(error_msg)
        task_record.mark_as_failed(
            error_msg,
            result_data={
                "success": False,
                "error": {
                    "type": "TaskNotRegistered",
                    "message": error_msg,
                },
            },
        )
        return {"success": False, "error": error_msg}

    task_instance = task_class()
    app_instance = resolve_task_app_instance(task_record)
    task_kwargs_by_task_name = task_kwargs_by_task_name or {}
    task_kwargs = {}
    if isinstance(task_kwargs_by_task_name, dict):
        task_kwargs = task_kwargs_by_task_name.get(task_record.task_name) or {}
    if progress_started_at:
        task_kwargs = {**task_kwargs, "_task_started_at": progress_started_at}

    # Validate inputs
    try:
        if task_kwargs:
            task_instance.validate_inputs(app_instance, **task_kwargs)
        else:
            task_instance.validate_inputs(app_instance)
    except Exception as e:
        import traceback

        error_msg = f"Input validation failed: {str(e)}"
        logger.error(error_msg)
        task_record.mark_as_failed(
            error_msg,
            result_data=_build_background_task_error_result(
                e,
                stage="validate_inputs",
                traceback_text=traceback.format_exc()[-10000:],
            ),
        )
        return {"success": False, "error": error_msg}

    # Execute the task
    try:
        if task_kwargs:
            result = task_instance.execute(app_instance, **task_kwargs)
        else:
            result = task_instance.execute(app_instance)
        task_record.mark_as_success(result_data=result)
        try:
            task_instance.on_success(app_instance, result)
        except Exception as hook_err:
            # Hooks should not be able to flip a successful task into a failed one.
            logger.warning(
                "Background task %s on_success hook failed for app %s: %s",
                task_record.task_name,
                task_record.app_instance_id,
                hook_err,
                exc_info=True,
            )

        logger.info(
            f"Background task {task_record.task_name} completed successfully for app {task_record.app_instance_id}"
        )
        return {"success": True, "result": result}

    except Exception as e:
        import traceback

        error_msg = str(e)
        logger.error(f"Background task {task_record.task_name} failed: {error_msg}", exc_info=True)

        # Check if should retry
        should_retry = task_instance.should_retry(e, task_record.retry_count)

        if should_retry and task_record.can_retry():
            # Schedule retry with exponential backoff
            # NOTE: compute delay before incrementing retry_count so the first retry is the smallest delay.
            retry_delay = task_instance.get_retry_delay(task_record.retry_count)
            logger.info(f"Retrying task {task_record.task_name} in {retry_delay} seconds")

            task_record.mark_as_retrying()
            try:
                task_instance.on_failure(app_instance, e)
            except Exception as hook_err:
                # Still retry even if the failure hook itself errors.
                logger.warning(
                    "Background task %s on_failure hook failed for app %s: %s",
                    task_record.task_name,
                    task_record.app_instance_id,
                    hook_err,
                    exc_info=True,
                )

            # Celery retries here are purely scheduling; DB retry_count/max_retries is the source of truth.
            raise self.retry(exc=e, countdown=retry_delay, max_retries=None)
        else:
            task_record.mark_as_failed(
                error_msg,
                result_data=_build_background_task_error_result(
                    e,
                    stage="execute",
                    traceback_text=traceback.format_exc()[-10000:],
                    retry_count=task_record.retry_count,
                    max_retries=task_record.max_retries,
                    should_retry=bool(should_retry),
                ),
            )
            try:
                task_instance.on_failure(app_instance, e)
            except Exception as hook_err:
                logger.warning(
                    "Background task %s on_failure hook failed for app %s: %s",
                    task_record.task_name,
                    task_record.app_instance_id,
                    hook_err,
                    exc_info=True,
                )

            return {"success": False, "error": error_msg, "is_critical": task_record.is_critical}


@shared_task
@transaction.atomic
def run_background_tasks(
    serialized_instance,
    app_slug,
    task_kwargs_by_task_name: dict[str, dict[str, Any]] | None = None,
    progress_started_at: str | None = None,
    skip_deploy: bool = False,
    task_names: list[str] | None = None,
    preserve_latest_user_action_on_failure: bool = False,
):
    """
    Orchestrates background tasks before deployment.

    Creates BackgroundTask records and executes them in order.
    Tasks with same execution_order run in parallel using Celery groups.

    Args:
        serialized_instance: Serialized app instance
        app_slug: App type slug
        task_kwargs_by_task_name: Optional mapping of task_name -> kwargs dict passed to
            validate_inputs/execute for that specific task.
        progress_started_at: ISO timestamp captured when the form was submitted. Used to scope
            the progress page without persisting a BackgroundTask run id.
        skip_deploy: When True, run the background-task workflow but do not enqueue Helm deployment.
        task_names: When provided, run only the named tasks that apply to this app type.
        preserve_latest_user_action_on_failure: Record task failures without replacing the app's current action.

    Returns:
        Dict with success status and task results
    """
    from celery import chain, group

    from apps.background_tasks.registry import TASK_REGISTRY
    from apps.models import BackgroundTask

    instance = deserialize(serialized_instance)
    logger.info(f"Running background tasks for app {instance.id} ({app_slug})")

    task_kwargs_by_task_name = task_kwargs_by_task_name or {}

    # Ensure draft saves only run metadata provisioning.
    if skip_deploy and instance.latest_user_action == "Draft":
        task_names = ["doi_provisioning"]
        preserve_latest_user_action_on_failure = True

    # Get tasks grouped by execution order
    tasks_by_order = TASK_REGISTRY.get_tasks_by_order(app_slug)
    if task_names is not None:
        selected_task_names = set(task_names)
        tasks_by_order = {
            order: [task_class for task_class in task_classes if task_class.task_name in selected_task_names]
            for order, task_classes in tasks_by_order.items()
        }
        tasks_by_order = {order: task_classes for order, task_classes in tasks_by_order.items() if task_classes}

    if not tasks_by_order:
        logger.info(f"No background tasks registered for app type {app_slug}")
        if skip_deploy:
            return {
                "success": True,
                "message": "No tasks to run, deployment skipped",
            }
        # Proceed directly to deployment, but only after this transaction commits.
        transaction.on_commit(lambda: deploy_resource.delay(serialized_instance))
        return {"success": True, "message": "No tasks to run, proceeding to deployment"}

    # Create BackgroundTask records for all tasks
    task_records = []
    task_timeout_by_id: dict[int, int] = {}
    for order, tasks in sorted(tasks_by_order.items()):
        for task_class in tasks:
            task_record = BackgroundTask.objects.create(
                app_instance=instance,
                task_name=task_class.task_name,
                task_type=task_class.task_type,
                is_critical=task_class.is_critical,
                execution_order=order,
                max_retries=task_class.max_retries,
                status="pending",
            )
            task_records.append(task_record)
            timeout = getattr(task_class, "timeout_seconds", 300) or 300
            # Provide a small hard-kill buffer above the soft limit.
            task_timeout_by_id[task_record.id] = int(timeout)
            logger.debug("Created task record %s for %s", task_record.id, task_class.task_name)

    # Execute tasks in order
    # Build a chain of groups for sequential execution of parallel tasks
    task_chain = []

    for order in sorted(tasks_by_order.keys()):
        # Get all task records for this order
        order_task_records = [tr for tr in task_records if tr.execution_order == order]

        if len(order_task_records) == 1:
            # Single task - add to chain directly
            tr = order_task_records[0]
            timeout = task_timeout_by_id.get(tr.id, 300)
            task_chain.append(
                execute_single_background_task.si(
                    task_db_id=tr.id,
                    task_kwargs_by_task_name=task_kwargs_by_task_name,
                    progress_started_at=progress_started_at,
                ).set(
                    soft_time_limit=timeout,
                    time_limit=timeout + 30,
                )
            )
        else:
            # Multiple tasks - run in parallel using group
            parallel_tasks = group(
                [
                    execute_single_background_task.si(
                        task_db_id=tr.id,
                        task_kwargs_by_task_name=task_kwargs_by_task_name,
                        progress_started_at=progress_started_at,
                    ).set(
                        soft_time_limit=task_timeout_by_id.get(tr.id, 300),
                        time_limit=task_timeout_by_id.get(tr.id, 300) + 30,
                    )
                    for tr in order_task_records
                ]
            )
            task_chain.append(parallel_tasks)

    # Finish by either starting deployment or recording that deployment was skipped.
    task_chain.append(
        check_tasks_and_deploy.s(
            instance.id,
            serialized_instance,
            progress_started_at,
            skip_deploy,
            preserve_latest_user_action_on_failure,
        )
    )

    # Execute the chain
    workflow = chain(*task_chain)
    # Ensure BackgroundTask rows are committed before workers try to read them.
    transaction.on_commit(lambda: workflow.apply_async())

    logger.info(f"Started background task workflow for app {instance.id}")
    return {"success": True, "message": f"Started {len(task_records)} background tasks"}


@shared_task
@transaction.atomic
def check_tasks_and_deploy(
    previous_results,
    app_instance_id,
    serialized_instance,
    progress_started_at: str | None = None,
    skip_deploy=False,
    preserve_latest_user_action_on_failure=False,
):
    """
    Check if all critical tasks succeeded, then deploy if appropriate.

    This is called as the final step in the background task chain.

    Args:
        previous_results: Results from previous tasks in chain
        app_instance_id: App instance ID
        serialized_instance: Serialized app instance for deployment
    """
    from apps.models import BackgroundTask

    logger.info(f"Checking background tasks before deployment for app {app_instance_id}")

    # Get all tasks for this app instance
    task_qs = BackgroundTask.objects.filter(app_instance_id=app_instance_id).order_by("execution_order", "created_at")
    if progress_started_at:
        parsed_started_at = parse_datetime(progress_started_at)
        if parsed_started_at is not None:
            task_qs = task_qs.filter(created_at__gte=parsed_started_at)
    tasks = select_latest_task_records(list(task_qs))

    # Check if any critical tasks failed in the latest logical run.
    failed_critical_tasks = [task for task in tasks if task.is_critical and task.status == "failed"]

    if failed_critical_tasks:
        failed_names = [task.task_name for task in failed_critical_tasks]
        from apps.background_tasks.feature_flags import (
            background_tasks_nonblocking_deploy,
        )

        if background_tasks_nonblocking_deploy():
            warning_msg = (
                "Critical background tasks failed: "
                f"{', '.join(failed_names)}. Deployment NOT blocked (waffle switch enabled)."
            )
            logger.warning(warning_msg)
            if not skip_deploy:
                transaction.on_commit(lambda: deploy_resource.delay(serialized_instance))
            return {
                "success": False,
                "deployed": not skip_deploy,
                "warning": warning_msg,
                "failed_tasks": failed_names,
                "blocked": False,
            }

        error_msg = f"Critical background tasks failed: {', '.join(failed_names)}. Deployment blocked."
        logger.error(error_msg)

        if not preserve_latest_user_action_on_failure:
            instance = deserialize(serialized_instance)
            instance.latest_user_action = "Failed"
            instance.save(update_fields=["latest_user_action"])

        return {
            "success": False,
            "deployed": False,
            "error": error_msg,
            "failed_tasks": failed_names,
            "blocked": True,
        }

    # All critical tasks passed - proceed with deployment unless skip_deploy is True
    if skip_deploy:
        logger.info(f"All critical tasks passed for app {app_instance_id}. Skipping deployment (skip_deploy=True).")
        return {
            "success": True,
            "deployed": False,
            "message": "All tasks completed, deployment skipped (skip_deploy=True)",
        }
    else:
        logger.info(f"All critical tasks passed for app {app_instance_id}. Proceeding with deployment.")
        transaction.on_commit(lambda: deploy_resource.delay(serialized_instance))
        return {
            "success": True,
            "deployed": True,
            "message": "All tasks completed, deployment started",
        }


@shared_task
def retry_background_task(task_id: int):
    """
    Manually retry a failed background task.

    Args:
        task_id: BackgroundTask ID

    Returns:
        Dict with success status
    """
    from apps.models import BackgroundTask

    try:
        task_record = BackgroundTask.objects.get(id=task_id)
    except BackgroundTask.DoesNotExist:
        logger.error(f"BackgroundTask {task_id} not found")
        return {"success": False, "error": "Task not found"}

    # Only allow retrying failed tasks here to avoid duplicate concurrent executions
    # when Celery already has a retry scheduled ("retrying").
    if task_record.status != "failed":
        return {
            "success": False,
            "error": f"Task status is '{task_record.status}', can only retry failed tasks",
        }

    # Reset task state
    task_record.status = "pending"
    task_record.error_message = ""
    task_record.retry_count = 0
    task_record.started_at = None
    task_record.completed_at = None
    task_record.result_data = None
    task_record.celery_task_id = ""
    task_record.save()

    # Execute the task
    execute_single_background_task.delay(task_id)

    logger.info(f"Manually retrying background task {task_id}")
    return {"success": True, "message": "Task retry initiated"}
