import base64
import json
import re
import subprocess
from datetime import datetime
from urllib.parse import urlencode

import dateutil.parser
import requests
from django.conf import settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse, HttpResponseForbidden, JsonResponse
from django.shortcuts import (
    Http404,
    HttpResponseRedirect,
    get_object_or_404,
    render,
    reverse,
)
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.utils.http import content_disposition_header
from django.utils.safestring import mark_safe
from django.views import View
from guardian.decorators import permission_required_or_403
from rest_framework.exceptions import NotFound

from apps.constants import INVENIO_RECORD_REMOVAL_REASON_LABELS, AppActionOrigin
from apps.environment_variables import (
    ENVIRONMENT_NAME,
    public_environment_configuration,
)
from apps.types_.app_stats import AppStats
from apps.types_.subdomain import SubdomainCandidateName, SubdomainChangeError
from common.auth_cache import (
    build_cache_key,
    get_cached_value,
    is_cache_miss,
    set_cached_value,
)
from doi_minting.services.invenio_svc import (
    InvenioClientError,
    InvenioClientRequestError,
    InvenioService,
    RecordDeletedError,
)
from projects.models import Project
from projects.permissions import CachedProjectPermissionRequiredMixin
from studio.utils import get_logger

from .app_registry import APP_REGISTRY
from .gpu import GpuUnavailableError
from .helpers import (
    can_access_draft_instance,
    create_instance_from_form,
    generate_schema_org_compliant_app_metadata,
    get_app_stats_summary,
    get_minio_usage,
)
from .models import BaseAppInstance
from .progress import (
    build_progress_state,
    build_progress_status_api_url,
    build_project_app_path,
    get_draft_workflow_from_request,
    get_progress_mode_from_request,
    get_progress_started_at_from_request,
    get_progress_tasks,
    get_project_app_instance,
    get_skip_deploy_from_request,
    serialize_tasks,
    summarize_tasks,
)
from .tasks import delete_resource

logger = get_logger(__name__)

User = get_user_model()


def _should_restrict_deployment_details(request, instance):
    return (
        not instance.app.should_display_deployment_details
        and not request.user.is_staff
        and not request.user.is_superuser
    )


def _background_task_status_cache_timeout() -> int:
    return getattr(settings, "BACKGROUND_TASK_STATUS_CACHE_TIMEOUT", 2)


def _build_background_task_status_cache_key(
    user_id: int,
    project_slug: str,
    app_slug: str,
    app_id: int | str,
    progress_mode: str,
    progress_started_at,
    skip_deploy: bool,
    draft_workflow: bool,
) -> str:
    started_at = progress_started_at.isoformat() if progress_started_at is not None else ""
    return build_cache_key(
        "background_task_status",
        user_id,
        project_slug,
        app_slug,
        app_id,
        progress_mode,
        started_at,
        skip_deploy,
        draft_workflow,
    )


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class GetLogs(View):
    template = "apps/logs.html"

    def get_instance(self, project, app_slug, app_id, post=False):
        model_class = APP_REGISTRY.get_orm_model(app_slug)
        if model_class:
            try:
                return model_class.objects.get(pk=app_id, project=project)
            except model_class.DoesNotExist as exc:
                message = "An app with this id does not exist in this project."
                if post:
                    return JsonResponse({"error": message}, status=404)
                raise Http404(message) from exc
        else:
            message = f"Could not find model for slug {app_slug}"
            if post:
                return JsonResponse({"error": message}, status=404)
            else:
                logger.error(message)
                raise PermissionDenied()

    def get_project(self, project_slug, post=False):
        try:
            project = Project.objects.get(slug=project_slug)
            return project
        except Project.DoesNotExist:
            message = "error: Project not found"
            if post:
                return JsonResponse({"error": message}, status=404)
            else:
                logger.error(message)
                raise PermissionDenied()

    def get(self, request, project, app_slug, app_id):
        project = self.get_project(project)
        instance = self.get_instance(project, app_slug, app_id)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()

        context = {"instance": instance, "project": project}
        return render(request, self.template, context)

    def post(self, request, project, app_slug, app_id):
        # Validate project and instance existence
        project = self.get_project(project, post=True)
        if isinstance(project, JsonResponse):
            return project
        instance = self.get_instance(project, app_slug, app_id, post=True)
        if isinstance(instance, JsonResponse):
            return instance
        if not can_access_draft_instance(instance, request.user):
            return JsonResponse({"error": "Permission denied"}, status=403)

        if instance.subdomain is None:
            return JsonResponse({"error": "This app has been deleted and no longer has logs."}, status=404)

        # get container name from UI (subdomain or copy-to-pvc) if none exists then use subdomain name
        container = request.POST.get("container", "") or instance.subdomain.subdomain

        # Perform data validation
        if not SubdomainCandidateName(container, project.id).is_valid() and container != "":
            # Handle the validation error
            return JsonResponse({"error": "Invalid container value. It must be alphanumeric or empty."}, status=403)

        if not getattr(instance, "logs_enabled", False):
            return JsonResponse({"error": "Logs not enabled for this instance"}, status=403)

        if not settings.LOKI_SVC:
            return JsonResponse({"error": "LOKI_SVC not set"}, status=403)

        logs = []
        try:
            url = settings.LOKI_SVC + "/loki/api/v1/query_range"
            container = "serve" if instance.app.slug == "shinyproxyapp" else container
            log_query = '{{release="{release}", container="{container}"}}'.format(
                release=instance.subdomain.subdomain,
                container=container,
            )
            logger.info(f"Log query: {log_query}")

            query_params = {
                "query": log_query,
                "limit": 500,
                "since": "24h",
            }

            res = requests.get(url, params=query_params, timeout=(3.05, 20))
            res.raise_for_status()  # Raise an HTTPError for bad responses (4xx and 5xx)

            res_json = res.json().get("data", {}).get("result", [])

            for item in res_json:
                for log_line in reversed(item["values"]):
                    # Separate timestamp and log message
                    timestamp, log_message = log_line[0], log_line[1]
                    if len(log_message) < 2:
                        continue  # Skip log lines that do not have a message

                    # Parse and format the timestamp
                    try:
                        formatted_time = datetime.fromtimestamp(int(timestamp) / 1e9).strftime("%Y-%m-%d %H:%M:%S")
                        logs.append([formatted_time, log_message])
                    except ValueError as ve:
                        logger.warning(f"Timestamp parsing failed: {ve}")
                        logs.append(["-", log_message])
                        continue

        except requests.RequestException as e:
            logger.error(f"HTTP request failed: {e}", exc_info=True)
            return JsonResponse({"error": "Failed to retrieve logs from Loki"}, status=500)
        except KeyError as e:
            logger.error(f"Unexpected response format: {e}", exc_info=True)
            return JsonResponse({"error": "Unexpected response format from Loki"}, status=500)
        except Exception as e:
            logger.error(f"An unexpected error occurred: {e}", exc_info=True)
            return JsonResponse({"error": "An unexpected error occurred"}, status=500)

        return JsonResponse({"data": logs})


class GetStatusView(CachedProjectPermissionRequiredMixin):
    project_url_kwarg = "project"

    def post(self, request, project):
        body = request.POST.get("apps", "")

        result = {}

        if len(body) > 0:
            arr = body.split(",")

            for orm_model in APP_REGISTRY.iter_orm_models():
                instances = orm_model.objects.filter(pk__in=arr, project__slug=project)

                for instance in instances:
                    if not can_access_draft_instance(instance, request.user):
                        continue
                    # Draft apps are not deployed, so no status to display.
                    if instance.latest_user_action == "Draft":
                        status = ""
                        status_group = ""
                    else:
                        status = instance.get_app_status()
                        status_group = instance.get_status_group()

                    # Also set the k8s app status
                    k8s_app_status_object = instance.k8s_user_app_status
                    if k8s_app_status_object:
                        k8s_app_status = k8s_app_status_object.status
                    else:
                        k8s_app_status = None

                    obj = {
                        "status": status,
                        "statusGroup": status_group,
                        "latestUserAction": instance.latest_user_action,
                        "k8sStatus": k8s_app_status,
                    }

                    result[f"{instance.app.slug}-{instance.pk}"] = obj

            return JsonResponse(result)

        return JsonResponse(result)


@permission_required_or_403("can_view_project", (Project, "slug", "project"))
def delete(request, project, app_slug, app_id):
    model_class = APP_REGISTRY.get_orm_model(app_slug)
    logger.info(f"Deleting app type {model_class} with id {app_id}")

    if model_class is None:
        raise PermissionDenied()

    instance = model_class.objects.filter(pk=app_id, project__slug=project).first() if app_id else None

    if instance is None:
        raise PermissionDenied()
    if not can_access_draft_instance(instance, request.user):
        raise PermissionDenied()

    if not instance.app.user_can_delete:
        return HttpResponseForbidden()

    # Prevent deletion of public apps with published DOIs (unless user is admin)
    if (
        not request.user.is_superuser
        and hasattr(instance, "access")
        and instance.access == "public"
        and hasattr(instance, "app_doi")
        and instance.app_doi
    ):
        return HttpResponseForbidden("Cannot delete public apps with published DOIs.")

    # Discard any unpublished DOI draft associated with this app
    if (
        hasattr(instance, "invenio_record_id")
        and instance.invenio_record_id
        and getattr(instance, "access", None) != "public"
    ):
        invenio_svc = InvenioService()
        invenio_svc.delete_draft_record(instance.invenio_record_id)

    serialized_instance = instance.serialize()

    delete_resource.delay(serialized_instance, AppActionOrigin.USER.value, release_subdomain=True)

    # fix: in case appinstance is public switch to private
    instance.access = "private"
    # instance.save(update_fields=["access"])

    # Set latest_user_action to Deleting
    # This hides the app from the user UI
    instance.latest_user_action = "Deleting"
    instance.deleted_on = timezone.now()
    instance.save(update_fields=["latest_user_action", "deleted_on", "access"])

    return HttpResponseRedirect(
        reverse(
            "projects:details",
            kwargs={
                "project_slug": str(project),
            },
        )
    )


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class CreateApp(View):
    template_name = "apps/create_view.html"

    def get(self, request, project, app_slug, app_id=None):
        # TODO This is a bit confusing. project is actually project_slug. So it would be better to rename it
        # Look in studio/urls.py There is <project>. It's being passed from here there
        # But need to make sure, that that's the only place where it's being passed
        project_slug = project
        project = Project.objects.get(slug=project_slug)

        if request.user.is_superuser and project.status == "deleted":
            return HttpResponse("This project has been deleted by the user.")

        try:
            form = self.get_form(request, project, app_slug, app_id)
        except PermissionDenied as e:
            # Check if this is a metadata fetch error by examining the message
            if "system error while fetching metadata" in str(e):
                messages.error(request, str(e))
                return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": project_slug}))
            else:
                # Re-raise if it's a different permission error
                raise

        if form is None or not getattr(form, "is_valid", False):
            raise PermissionDenied()

        form_header = "Update" if app_id else "Create"

        return render(
            request,
            self.template_name,
            {
                "form": form,
                "project": project,
                "app_id": app_id,
                "app_slug": app_slug,
                "form_header": form_header,
                "user": request.user,
                "model_name": str(APP_REGISTRY.get_orm_model(app_slug).__name__).lower(),
            },
        )

    def post(self, request, project, app_slug, app_id=None):
        # App id is used when updating an existing app instance Form construction
        # and validation here perform external I/O and risk session timeouts. The actual
        # DB writes are already wrapped atomically inside create_instance_from_form().
        # TODO Same as in get method
        project_slug = project
        project = Project.objects.get(slug=project_slug)
        is_save_draft = request.POST.get("action") == "save_draft"

        form = self.get_form(request, project, app_slug, app_id)
        if form is None:
            raise PermissionDenied()

        def render_form_with_errors():
            form_header = "Update" if app_id else "Create"
            return render(
                request,
                self.template_name,
                {
                    "form": form,
                    "project": project,
                    "app_id": app_id,
                    "app_slug": app_slug,
                    "form_header": form_header,
                    "user": request.user,
                    "model_name": str(APP_REGISTRY.get_orm_model(app_slug).__name__).lower(),
                },
            )

        if not form.is_valid():
            if is_save_draft and getattr(form, "draft_visibility", None):
                # Restore the submitted visibility after draft validation.
                form.data = form.data.copy()
                form.data["access"] = form.draft_visibility
            return render_form_with_errors()

        # Otherwise we can create the instance
        try:
            result = create_instance_from_form(form, project, app_slug, app_id)
        except GpuUnavailableError as exc:
            # Another request may have claimed the last GPU after this form
            # validated, check and return as a form error if needed.
            form.add_error("flavor", exc.ui_error)
            return render_form_with_errors()
        except SubdomainChangeError as exc:
            form.add_error("subdomain", exc.ui_error)
            return render_form_with_errors()

        # Redirects everyone (including admins) after creation; admins can still
        # open the deployment pages (/progress, /details, /tasks) directly.
        if not is_save_draft and not form.instance.app.should_display_deployment_details:
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": project_slug}))

        if not result.workflow_started:
            return HttpResponseRedirect(
                build_project_app_path(str(project_slug), f"details/{app_slug}/{result.instance_id}")
            )

        progress_url = build_project_app_path(str(project_slug), f"progress/{app_slug}/{result.instance_id}")
        progress_query = {}
        if result.progress_started_at:
            progress_query["started_at"] = result.progress_started_at
        if result.skip_deploy:
            progress_query["skip_deploy"] = "true"
        if is_save_draft:
            progress_query["draft"] = "true"
        if progress_query:
            progress_url = f"{progress_url}?{urlencode(progress_query)}"
        return HttpResponseRedirect(progress_url)

    def get_form(self, request, project, app_slug, app_id):
        model_class, form_class = APP_REGISTRY.get(app_slug)

        logger.info(f"Creating app type {model_class}")
        if not model_class or not form_class:
            logger.error("Could not fetch model or form")
            return None

        # Check if user is allowed
        user_can_edit = False
        user_can_create = False

        if app_id:
            # Updating an existing app instance
            user_can_edit = model_class.objects.user_can_edit(request.user, project, app_slug)
            instance = model_class.objects.filter(pk=app_id, project=project).first()
        else:
            # Create a new app instance
            user_can_create = model_class.objects.user_can_create(request.user, project, app_slug)
            instance = None

        if app_id and instance is None:
            return None
        if app_id and not can_access_draft_instance(instance, request.user):
            return None

        is_save_draft = request.method == "POST" and request.POST.get("action") == "save_draft"
        model_supports_draft = any(value == "draft" for value, _ in model_class._meta.get_field("access").choices)
        can_save_draft = (
            getattr(form_class, "draft_action_enabled", True)
            and model_supports_draft
            and (instance is None or instance.latest_user_action == "Draft")
        )
        if is_save_draft and not can_save_draft:
            raise PermissionDenied("Saving this app as a draft is not allowed.")

        if user_can_edit or user_can_create:
            form_data = request.POST or None
            draft_visibility = None
            if is_save_draft:
                form_data = request.POST.copy()
                submitted_access = form_data.get("access")
                valid_access_values = {
                    value for value, _ in model_class._meta.get_field("access").choices if value != "draft"
                }
                if submitted_access in valid_access_values:
                    draft_visibility = submitted_access
                form_data["access"] = "draft"
            form = form_class(form_data, project_pk=project.pk, instance=instance, request=request)
            if is_save_draft:
                form.draft_visibility = draft_visibility

            # Disable access field for public apps to prevent changing access mode
            if app_id and instance and hasattr(instance, "access") and instance.access == "public":
                if hasattr(form, "fields") and "access" in form.fields:
                    form.fields["access"].disabled = True
                    if app_slug in ("depictio", "tissuumaps"):
                        form.fields["access"].help_text = "The permission level for Public apps cannot be changed."
                    else:
                        form.fields["access"].help_text = mark_safe(
                            "The permission level for Public apps cannot be changed. "
                            "That is because a Digital Object Identifier (DOI) has been "
                            "registered with the information about this app. "
                            "See our <a target='_blank' href='/docs/doi/'>User guide for more info on DOIs</a>."
                        )

            return form
            # Maybe this makes typing hard.
        else:
            return None


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class DeploymentProgressView(View):
    template = "apps/deployment_progress.html"

    def get(self, request, project, app_slug, app_id):
        project_obj, instance = get_project_app_instance(project, app_slug, app_id)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()
        skip_deploy = get_skip_deploy_from_request(request)
        draft_workflow = instance.latest_user_action == "Draft" and (
            get_draft_workflow_from_request(request) or skip_deploy
        )
        if not draft_workflow and _should_restrict_deployment_details(request, instance):
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": project_obj.slug}))

        progress_mode = get_progress_mode_from_request(request) or "deploy"
        progress_started_at = get_progress_started_at_from_request(request)
        progress_state = build_progress_state(
            instance,
            progress_mode=progress_mode,
            progress_started_at=progress_started_at,
            skip_deploy=skip_deploy,
            draft_workflow=draft_workflow,
        )

        detail_url = build_project_app_path(str(project_obj.slug), f"details/{app_slug}/{instance.pk}")
        form_url = build_project_app_path(str(project_obj.slug), f"settings/{app_slug}/{instance.pk}")
        project_url = reverse("projects:details", kwargs={"project_slug": project_obj.slug})

        context = {
            "instance": instance,
            "app_slug": app_slug,
            "deployment": progress_state["deployment"],
            "initial_steps_json": json.dumps(progress_state["steps"]),
            "status_api_url": build_progress_status_api_url(
                project_obj.slug,
                app_slug,
                instance.pk,
                progress_mode=progress_mode,
                progress_started_at=progress_started_at,
                skip_deploy=skip_deploy,
                draft_workflow=draft_workflow,
            ),
            "detail_url": detail_url,
            "form_url": form_url,
            "project_url": project_url,
            "success_url": project_url if draft_workflow else detail_url,
            "is_draft_workflow": draft_workflow,
        }

        return render(request, self.template, context)


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class AppDetailsView(View):
    template = "apps/deployment_details.html"

    def get(self, request, project, app_slug, app_id):
        project_obj, instance = get_project_app_instance(project, app_slug, app_id)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()
        if _should_restrict_deployment_details(request, instance):
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": project_obj.slug}))

        progress_state = build_progress_state(instance, progress_mode="details")
        tasks_data = progress_state["tasks"]

        description = getattr(instance, "description", "")
        source_code_url = getattr(instance, "source_code_url", "")
        image = getattr(instance, "image", "")
        tags = list(
            dict.fromkeys(
                item.get("subject", "")
                for item in (getattr(instance, "subjects_keywords", None) or [])
                if isinstance(item, dict) and item.get("subject")
            )
        )
        access = getattr(instance, "access", "")
        details_rows = [
            ("Type", instance.app.name),
            ("Project", project_obj.name),
            ("Status", instance.get_app_status()),
            ("Permissions", access.title() if access else ""),
            ("Subdomain", instance.subdomain.subdomain if instance.subdomain else ""),
            ("URL", instance.url or ""),
            ("Source code", source_code_url),
            ("Docker image", image),
        ]

        context = {
            "instance": instance,
            "project": project_obj,
            "recent_tasks": tasks_data,
            "summary": progress_state["summary"],
            "deployment": progress_state["deployment"],
            "description": description,
            "details_rows": details_rows,
            "tags": tags,
            "project_url": reverse("projects:details", kwargs={"project_slug": project_obj.slug}),
            "public_details_url": (
                reverse("app-details", kwargs={"record_id": instance.pk})
                if access == "public" and not settings.INVENIO_MOCK_MODE
                else ""
            ),
            "background_tasks_url": reverse(
                "apps:background_tasks",
                kwargs={"project": project_obj.slug, "app_slug": app_slug, "app_id": instance.pk},
            ),
            "status_api_url": build_progress_status_api_url(
                project_obj.slug, app_slug, instance.pk, progress_mode="details"
            ),
        }
        return render(request, self.template, context)


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class SecretsView(View):
    """This view is used to display the secrets only of an MLFlow instance for now"""

    template = "apps/secrets_view.html"

    def get(self, request, project, app_slug, app_id):
        _, instance = get_project_app_instance(project, app_slug, app_id)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()

        username, password = None, None
        subdomain = instance.subdomain
        # If release name contains chart name it will be used as a full name.
        # see here: https://github.com/bitnami/charts/blob/main/bitnami/common/templates/_names.tpl#L21-L37
        if "mlflow" in subdomain.subdomain.lower():
            secret_name = f"{subdomain.subdomain}-tracking"
        else:
            secret_name = f"{subdomain.subdomain}-mlflow-tracking"
        try:
            result = subprocess.run(
                ("kubectl get secret " f"--namespace {settings.NAMESPACE} {secret_name} " "-o json").split(),
                check=True,
                text=True,
                capture_output=True,
                timeout=10,
            )

            secret = json.loads(result.stdout)
            data = secret["data"]
            username = base64.b64decode(data["admin-user"]).decode()
            password = base64.b64decode(data["admin-password"]).decode()

        except subprocess.CalledProcessError as exc:
            message = exc.stderr
            if "NotFound" in message:
                messages.error(
                    request,
                    (
                        "Secret or Namespace does not exist. Please try again later. "
                        "If the problem persists, please contact us at serve@scilifelab.se."
                    ),
                )
            elif "Forbidden" in message:
                messages.error(request, "Insufficient Kubernetes permission. Please contact us at serve@scilifelab.se.")
            else:
                messages.error(
                    request,
                    "An error occurred while retrieving MLFlow credentials. Please contact us at serve@scilifelab.se.",
                )
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": str(project)}))
        except subprocess.TimeoutExpired:
            logger.exception("Retrieving MLFlow credentials timed out.")
            messages.error(request, "Retrieving MLFlow credentials timed out. Please try again later.")
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": str(project)}))

        minio_used_gib = minio_total_gib = minio_remaining_gib = None
        result = get_minio_usage(f"{subdomain.subdomain}-minio")
        if result is not None:
            minio_used_gib, minio_total_gib = result
            minio_remaining_gib = minio_total_gib - minio_used_gib

        context = {
            "mlflow_username": username,
            "mlflow_password": password,
            "mlflow_url": instance.url,
            "minio_used_gib": minio_used_gib,
            "minio_total_gib": minio_total_gib,
            "minio_remaining_gib": minio_remaining_gib,
        }

        return render(request, self.template, context)


def get_app_stats(request, app: BaseAppInstance | None) -> AppStats | None:
    """
    Visit statistics of an app for its analytics card, fetched daily from Matomo into AppDailyStats.
    Only the app owner sees the top page paths. If the statistics cannot be read, the card is hidden
    so that the page still loads.
    """
    try:
        if app is None or app.subdomain is None:
            return None
        is_owner = request.user.is_authenticated and app.owner_id == request.user.id
        return get_app_stats_summary(app.subdomain.subdomain, include_paths=is_owner)
    except Exception:
        logger.exception(f"Could not read the app stats of app {app.pk if app else None}")
        return None


def record_lookup(request, record_id):
    if record_id.isdigit():
        app_baseinstance = get_object_or_404(BaseAppInstance, pk=record_id)
        app_slug = app_baseinstance.app.slug
        model_class = APP_REGISTRY.get_orm_model(app_slug)
        if not model_class:
            logger.error(f"Missing model for slug: {app_slug}")
            raise PermissionDenied("Application model not found")
        app = model_class.objects.get(pk=record_id)
        # TO-DO: In the future, we will still show a page to those users who have access rights to the
        # app but from a different view
        if app.access != "public":
            logger.error(f"App with app id '{record_id}' is not 'Public', raising PermissionDenied error")
            raise PermissionDenied("You don't have permission to view this app's metadata")
        # TO-DO: Below is a temporary solution while there is no invenio_record_id for some public apps
        # We will remove the below view and the corresponding template once all public apps have an
        # invenio record associated with them.
        if app.invenio_record_id and not settings.INVENIO_MOCK_MODE:
            invenio_record_id = app.invenio_record_id
        else:
            return app_metadata(request, app_id=record_id)
    else:
        invenio_record_id = record_id
    return app_details(request, invenio_record_id=invenio_record_id)


def app_details(request, invenio_record_id):
    invenio_svc = InvenioService()

    # Get raw record data
    try:
        record = invenio_svc.get_record_data(invenio_record_id)
    except InvenioClientRequestError as e:
        # Check if this is likely a 404 based on the error message
        if "404" in str(e) or "not found" in str(e).lower():
            logger.warning(f"Record not found for requested invenio_record_id={invenio_record_id}")
            raise Http404("Record not found")
        else:
            logger.error(f"Client error when retrieving invenio record with id {invenio_record_id}: {e}")
            raise
    except RecordDeletedError as e:
        logger.info(f"Record deleted error returned for requested invenio_record_id={invenio_record_id}")
        return app_tombstone(request, e.tombstone_data)
    except InvenioClientError as e:
        logger.error(f"Something went wrong when retrieving invenio record with id {invenio_record_id}: {e}")
        raise

    # TO-DO: check how we deal with the case when the record is in Draft or Registered state

    # Extract app metadata
    app_metadata = invenio_svc.extract_app_metadata(record)
    if app_metadata is None:
        logger.warning(f"Metadata could not be extracted for requested invenio_record_id={invenio_record_id}")
        raise Http404("Record metadata not found")

    # Extract related work
    related_work = []
    if app_metadata.related_identifiers:
        for related_identifier in app_metadata.related_identifiers:
            relation_type_id = ""
            if related_identifier.relation_type:
                relation_type_id = related_identifier.relation_type.id

            if related_identifier.scheme != "doi" or relation_type_id != "issupplementto":
                continue

            doi = related_identifier.identifier.strip()
            doi_url = doi if doi.startswith("https://doi.org/") else f"https://doi.org/{doi}"

            publication_type = ""
            if related_identifier.resource_type:
                title = related_identifier.resource_type.title or {}
                publication_type = title.get("en") or related_identifier.resource_type.id

            related_work.append(
                {
                    "type": publication_type,
                    "doi": doi,
                    "doi_url": doi_url,
                }
            )

    # Variable for some extracted and other data about the app
    app_otherdata = {}

    serve_pk = next((i.identifier for i in app_metadata.identifiers if i.scheme == "other"), None)
    app_otherdata["app_pk"] = serve_pk.split(":", 1)[1] if serve_pk and ":" in serve_pk else None

    # Extract deployment + technical info from technical info description in the metadata
    technical_description = next(
        (
            d.description
            for d in (app_metadata.additional_descriptions or [])
            if d.type and d.type.id == "technical-info"
        ),
        "",
    )

    technical_parts = {}
    technical_description, has_environment_values, environment_values_json = technical_description.partition(
        "; Environment variables: "
    )
    if technical_description:
        technical_parts = {
            key.strip(): value.strip()
            for part in technical_description.strip().strip(";").split(";")
            if ":" in part
            for key, value in [part.split(":", 1)]
        }

    app_otherdata["app_url"] = technical_parts.get("URL of latest version deployment")
    app_otherdata["docker_image"] = technical_parts.get("Docker image")
    app_otherdata["docker_port"] = technical_parts.get("Docker image port")
    if has_environment_values:
        try:
            environment_values = json.loads(environment_values_json.rstrip("; "))
        except (TypeError, ValueError):
            environment_values = {}
        environment_values = (
            {
                name: value
                for name, value in environment_values.items()
                if isinstance(name, str) and ENVIRONMENT_NAME.fullmatch(name) and isinstance(value, str)
            }
            if isinstance(environment_values, dict)
            else {}
        )
        environment_names = list(environment_values)
    else:
        try:
            environment_names = json.loads(technical_parts.get("Environment variable names", "[]"))
        except (TypeError, ValueError):
            environment_names = []
    app_otherdata["environment_names"] = (
        [name for name in environment_names if isinstance(name, str) and ENVIRONMENT_NAME.fullmatch(name)]
        if isinstance(environment_names, list)
        else []
    )
    if has_environment_values:
        app_otherdata["environment_configuration"] = json.dumps(environment_values)
    else:
        app_pk = app_otherdata["app_pk"]
        base_app = (
            BaseAppInstance.objects.select_related("app").filter(pk=app_pk).first()
            if app_pk and app_pk.isdigit()
            else None
        )
        model_class = APP_REGISTRY.get_orm_model(base_app.app.slug) if base_app else None
        current_app = model_class.objects.filter(pk=app_pk).first() if model_class else None
        app_otherdata["environment_configuration"] = json.dumps(
            public_environment_configuration(current_app)
            if current_app and current_app.invenio_record_id == invenio_record_id
            else {}
        )
    app_otherdata["has_unlisted_environment_variables"] = (
        technical_parts.get("Additional variables from Secret imports") == "true"
    )
    mounted_volume = technical_parts.get("Mounted volume")
    app_otherdata["mounted_volume"] = mounted_volume.lower() == "true" if mounted_volume else None
    app_otherdata["volume_mount_path"] = technical_parts.get("Volume mount path")
    app_otherdata["source_code_url"] = technical_parts.get("App source code URL")

    # Get version info
    app_pids = invenio_svc.extract_app_pids(record)
    app_versions_obj = invenio_svc.get_app_versions(invenio_record_id)
    versions = app_versions_obj.versions if app_versions_obj else []

    doi_prefix = f"{settings.DOI_PREFIX}."
    for version in versions:
        if version.doi and not version.doi.lower().startswith(doi_prefix.lower()):
            logger.error(
                "DOI '%s' does not start with expected prefix '%s'",
                version.doi,
                doi_prefix,
            )
    app_otherdata["versions"] = [
        {
            "index": version.index,
            "doi": version.doi,
            "doi_string_end": (
                version.doi[len(doi_prefix) :]
                if version.doi and version.doi.lower().startswith(doi_prefix.lower())
                else None
            ),
        }
        for version in versions
    ]
    app_otherdata["current_version_doi"] = app_pids.doi.identifier if app_pids and app_pids.doi else None
    app_otherdata["current_version"] = None
    app_otherdata["latest_version_doi"] = None

    if app_otherdata["versions"]:
        current_version_doi = app_otherdata["current_version_doi"]
        app_otherdata["current_version"] = next(
            (v["index"] for v in app_otherdata["versions"] if v["doi"] == current_version_doi),
            None,
        )
        latest_version = max(
            app_otherdata["versions"],
            key=lambda v: v["index"],
            default=None,
        )

        app_otherdata["latest_version_doi"] = latest_version["doi"] if latest_version else None
        app_otherdata["latest_version_doi_string_end"] = latest_version["doi_string_end"] if latest_version else None

    # Get parent info
    app_parent = invenio_svc.extract_app_parent(record)
    app_otherdata["parent_doi"] = (
        app_parent.pids.doi.identifier if app_parent and app_parent.pids and app_parent.pids.doi else None
    )
    app_pk = app_otherdata["app_pk"]
    # Get app status group (not status directly)
    app_status_group = None
    if app_pk and app_pk.isdigit():
        base_app = BaseAppInstance.objects.select_related("app").filter(pk=8).first()
        if base_app is not None:
            app_status_group = base_app.get_status_group()

    stats_app = (
        BaseAppInstance.objects.select_related("subdomain").filter(pk=app_pk).first()
        if app_pk and app_pk.isdigit()
        else None
    )
    app_stats = get_app_stats(request, stats_app)

    context = {
        "app_metadata": app_metadata,
        "related_work": related_work,
        "app_otherdata": app_otherdata,
        "app_stats": app_stats,
        "app_status_group": app_status_group,
    }

    return render(request, "common/app_details.html", context)


# TO-DO: Below view is a temporary solution for while we still have items that do not have a corresponding
# invenio record. After we have invenio_record_id for all public apps we will remove this view.
def app_metadata(request, app_id):
    # First retrieve the app slug by id
    app = BaseAppInstance.objects.filter(pk=app_id).first()
    if app is None:
        raise NotFound("An app with this id does not exist.")
    app_slug = app.app.slug

    # Get app model instance
    model_class = APP_REGISTRY.get_orm_model(app_slug)
    if not model_class:
        logger.error(f"Missing model for slug: {app_slug}")
        raise PermissionDenied("Application model not found")

    app = model_class.objects.get(pk=app_id)

    if app.access != "public":
        logger.error(f"App with app id '{app_id}' is not 'Public', raising PermissionDenied error")
        raise PermissionDenied("You don't have permission to view this app's metadata")

    # Generate and parse schema
    schema_dict = json.loads(generate_schema_org_compliant_app_metadata(app))
    schema_dict["about"]["additionalProperty"][0]["value"] = dateutil.parser.parse(
        schema_dict["about"]["additionalProperty"][0]["value"]
    )

    # Handle JSON export
    if request.GET.get("format") == "json":
        filename = f"SciLifeLab_Serve_App_{app.name}_metadata.json"
        response = HttpResponse(
            generate_schema_org_compliant_app_metadata(app),
            content_type="application/json",
            headers={"Content-Disposition": content_disposition_header(True, filename)},
        )
        return response

    return render(
        request,
        "common/app_metadata.html",
        {"app": app, "schema_dict": schema_dict, "app_stats": get_app_stats(request, app)},
    )


def app_tombstone(request, tombstone_data):
    tombstone = tombstone_data.get("tombstone", {})

    removal_date_raw = tombstone.get("removal_date")
    removal_date = None
    if removal_date_raw:
        removal_date = datetime.fromisoformat(removal_date_raw).strftime("%Y-%m-%d")

    removal_reason_id = tombstone.get("removal_reason", {}).get("id")
    removal_reason_label = INVENIO_RECORD_REMOVAL_REASON_LABELS.get(removal_reason_id, removal_reason_id)

    removal_note = tombstone.get("note")

    citation_text = tombstone.get("citation_text", "")
    doi_url = None

    match = re.search(r"https://doi\.org/(\S+)", citation_text)
    if match:
        doi_url = match.group(0)

    return render(
        request,
        "common/app_tombstone.html",
        {
            "removal_date": removal_date,
            "removal_reason_label": removal_reason_label,
            "removal_note": removal_note,
            "doi_url": doi_url,
        },
    )


# Background Task Views
@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class BackgroundTasksView(View):
    """View to display background tasks for a specific app instance."""

    template = "apps/background_tasks.html"

    def get(self, request, project, app_slug, app_id):
        project_obj, instance = get_project_app_instance(project, app_slug, app_id)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()
        if _should_restrict_deployment_details(request, instance):
            return HttpResponseRedirect(reverse("projects:details", kwargs={"project_slug": project_obj.slug}))

        tasks = get_progress_tasks(instance)
        serialized_tasks = serialize_tasks(tasks)
        serialized_by_id = {task_data["id"]: task_data for task_data in serialized_tasks}
        for task in tasks:
            task_data = serialized_by_id.get(task.id, {})
            task.display_name = task_data.get("display_name", task.task_name)
            task.was_skipped = task_data.get("was_skipped", False)
            task.display_status = task_data.get("display_status", task.status)
            task.status_label = task_data.get("status_label", task.status)
            task.status_class = task_data.get("status_class", "secondary")
            task.has_validation_warning_value = task_data.get("has_validation_warning", False)
        summary = summarize_tasks(serialized_tasks)

        context = {
            "instance": instance,
            "project": project_obj,
            "tasks": tasks,
            "summary": summary,
            "app_slug": app_slug,
            "detail_url": build_project_app_path(str(project_obj.slug), f"details/{app_slug}/{instance.pk}"),
            "status_api_url": build_progress_status_api_url(
                project_obj.slug, app_slug, instance.pk, progress_mode="details"
            ),
        }

        return render(request, self.template, context)


class BackgroundTaskStatusAPI(CachedProjectPermissionRequiredMixin):
    """API endpoint to get task status for an app instance."""

    project_url_kwarg = "project"

    def get(self, request, project, app_slug, app_id):
        progress_mode = get_progress_mode_from_request(request) or "deploy"
        progress_started_at = get_progress_started_at_from_request(request)
        skip_deploy = get_skip_deploy_from_request(request)
        draft_workflow_requested = get_draft_workflow_from_request(request)

        try:
            _, instance = get_project_app_instance(project, app_slug, app_id)
        except (Http404, PermissionDenied):
            return JsonResponse({"error": "App instance not found"}, status=404)
        if not can_access_draft_instance(instance, request.user):
            return JsonResponse({"error": "App instance not found"}, status=404)
        draft_workflow = instance.latest_user_action == "Draft" and (draft_workflow_requested or skip_deploy)
        if not draft_workflow and _should_restrict_deployment_details(request, instance):
            return JsonResponse({"error": "Deployment details are available to administrators only."}, status=403)

        cache_timeout = _background_task_status_cache_timeout()
        cache_key = _build_background_task_status_cache_key(
            request.user.pk,
            project,
            app_slug,
            app_id,
            progress_mode,
            progress_started_at,
            skip_deploy,
            draft_workflow,
        )
        if cache_timeout > 0:
            cached_value = get_cached_value(cache_key)
            if not is_cache_miss(cached_value) and isinstance(cached_value, dict):
                return JsonResponse(cached_value)

        progress_state = build_progress_state(
            instance,
            progress_mode=progress_mode,
            progress_started_at=progress_started_at,
            skip_deploy=skip_deploy,
            draft_workflow=draft_workflow,
        )

        response_data = {
            "steps": progress_state["steps"],
            "tasks": progress_state["tasks"],
            "summary": progress_state["summary"],
            "deployment": progress_state["deployment"],
        }
        set_cached_value(cache_key, response_data, cache_timeout)
        return JsonResponse(response_data)


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project")),
    name="dispatch",
)
class RetryBackgroundTaskView(View):
    """View to manually retry a failed background task."""

    def post(self, request, project, app_slug, app_id, task_id):
        from apps.models import BackgroundTask
        from apps.tasks import retry_background_task

        # Get app instance to verify permissions
        model_class = APP_REGISTRY.get_orm_model(app_slug)
        if not model_class:
            return JsonResponse({"error": "Application model not found"}, status=404)

        try:
            instance = model_class.objects.get(pk=app_id, project__slug=project)
        except model_class.DoesNotExist:
            return JsonResponse({"error": "App instance not found"}, status=404)
        if not can_access_draft_instance(instance, request.user):
            raise PermissionDenied()
        if _should_restrict_deployment_details(request, instance):
            raise PermissionDenied("Deployment details are available to administrators only.")

        # Get the task
        try:
            task = BackgroundTask.objects.get(id=task_id, app_instance=instance)
        except BackgroundTask.DoesNotExist:
            return JsonResponse({"error": "Task not found"}, status=404)

        if task.status != "failed":
            return JsonResponse({"error": f"Cannot retry task with status '{task.status}'"}, status=400)

        # Trigger retry
        retry_background_task.delay(task_id)

        logger.info(f"User {request.user.username} initiated retry for task {task_id} " f"on app {app_id}")

        return JsonResponse({"success": True, "message": "Task retry initiated"})


class AdminBackgroundTasksView(View):
    """Admin view to see all background tasks across all apps."""

    template = "apps/admin_background_tasks.html"

    # NOTE: This view is mounted under /projects/<project>/apps/ so Django will pass `project` in kwargs.
    def get(self, request, project, *args, **kwargs):
        from apps.models import BackgroundTask

        # Only allow superusers
        if not request.user.is_superuser:
            raise PermissionDenied("Only administrators can access this page")

        # Get filter parameters
        status_filter = request.GET.get("status")
        app_type_filter = request.GET.get("app_type")
        is_critical_filter = request.GET.get("is_critical")

        # Start with all tasks
        tasks = BackgroundTask.objects.select_related(
            "app_instance", "app_instance__app", "app_instance__project"
        ).order_by("-created_at")

        # Apply filters
        if status_filter:
            tasks = tasks.filter(status=status_filter)

        if app_type_filter:
            tasks = tasks.filter(app_instance__app__slug=app_type_filter)

        if is_critical_filter:
            is_critical_bool = is_critical_filter.lower() == "true"
            tasks = tasks.filter(is_critical=is_critical_bool)

        # Pagination
        from django.core.paginator import Paginator

        paginator = Paginator(tasks, 50)  # Show 50 tasks per page
        page_number = request.GET.get("page")
        page_obj = paginator.get_page(page_number)

        # Get unique app types for filter dropdown
        from apps.models import Apps

        app_types = Apps.objects.all().order_by("name")

        context = {
            "page_obj": page_obj,
            "app_types": app_types,
            "status_filter": status_filter,
            "app_type_filter": app_type_filter,
            "is_critical_filter": is_critical_filter,
            "project": project,
        }

        return render(request, self.template, context)
