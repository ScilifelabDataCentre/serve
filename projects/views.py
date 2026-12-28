import logging
from collections import defaultdict
from itertools import chain

from django.apps import apps
from django.conf import settings as django_settings
from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.decorators import login_required
from django.core.exceptions import FieldDoesNotExist
from django.db.models import Model, Q
from django.http import (
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
    HttpResponseRedirect,
    JsonResponse,
)
from django.shortcuts import get_object_or_404, render, reverse
from django.template.loader import render_to_string
from django.utils.decorators import method_decorator
from django.views import View
from guardian.decorators import permission_required_or_403
from guardian.shortcuts import assign_perm, get_users_with_perms, remove_perm

from apps.app_registry import APP_REGISTRY
from apps.forms.volumes import VolumeResizeForm
from apps.models import BaseAppInstance, VolumeInstance
from common.privileges import has_privileged_access, is_privileged_user
from common.tasks import send_email_task

from .exceptions import ProjectCreationException, ProjectLimitReachedException
from .models import (
    Environment,
    Flavor,
    PersistentVolumeMountPath,
    Project,
    ProjectLog,
    ProjectTemplate,
)
from .permissions import (
    CachedProjectPermissionRequiredMixin,
    invalidate_project_permission,
)
from .tasks import create_resources_from_template, delete_project
from .validators import validate_limit_not_below_request

logger = logging.getLogger(__name__)
Apps = apps.get_model(app_label=django_settings.APPS_MODEL)
AppCategories = apps.get_model(app_label=django_settings.APPCATEGORIES_MODEL)
User = get_user_model()


class IndexView(View):
    def get(self, request):
        template = "projects/index.html"
        try:
            if request.user.is_superuser:
                projects = Project.objects.filter(status="active").distinct("pk")
            else:
                projects = Project.objects.filter(
                    Q(owner=request.user.id) | Q(authorized=request.user.id),
                    status="active",
                ).distinct("pk")
        except TypeError as err:
            projects = []
            logger.error(str(err), exc_info=True)

        request.session["next"] = "/projects/"

        user_can_create = Project.objects.user_can_create(request.user)

        context = {
            "projects": projects,
            "user_can_create": user_can_create,
        }

        return render(request, template, context)


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def settings(request, project_slug):
    try:
        projects = Project.objects.filter(Q(owner=request.user) | Q(authorized=request.user), status="active").distinct(
            "pk"
        )
    except TypeError as err:
        projects = []
        logger.error(str(err), exc_info=True)

    template = "projects/settings.html"
    if request.user.is_superuser:
        project = Project.objects.filter(
            Q(slug=project_slug),
        ).first()
    else:
        project = Project.objects.filter(
            Q(owner=request.user) | Q(authorized=request.user),
            Q(slug=project_slug),
        ).first()

    if request.user.is_superuser and project.status == "deleted":
        return HttpResponse("This project has been deleted by the user.")

    try:
        User._meta.get_field("is_user")
        platform_users = User.objects.filter(
            ~Q(pk=project.owner.pk),
            ~Q(username="AnonymousUser"),
            ~Q(username="admin"),
            is_user=True,
        )
    except FieldDoesNotExist:
        platform_users = User.objects.filter(
            ~Q(pk=project.owner.pk),
            ~Q(username="AnonymousUser"),
            ~Q(username="admin"),
        )

    # Flavors, environments and volume resizing managed by admins and privileged users.
    can_manage_project_resources = has_privileged_access(request.user, project)
    privileged_user_max_volume_size = getattr(django_settings, "PRIVILEGED_USER_MAX_VOLUME_SIZE_GB", 50)

    # Granting access, privileged or otherwise, is for the owner and admins.
    can_manage_project_access = project.owner_id == request.user.pk or request.user.is_superuser
    granted_ids = set(project.privileged_users.values_list("pk", flat=True))
    project_members = [
        {
            "user": member,
            "is_privileged_user": is_privileged_user(member),
            "has_privileged_access": member.pk in granted_ids,
        }
        for member in project.authorized.all()
    ]

    environments = Environment.objects.filter(project=project)
    apps_with_environment_option = (
        Apps.objects.filter(environment__isnull=False).order_by("slug", "-revision").distinct("slug")
    )

    flavors = Flavor.objects.filter(project=project)
    volumes = VolumeInstance.objects.filter(project=project).order_by("created_on")

    for volume in volumes:
        restored_size = volume.reconcile_resize()
        if restored_size is not None:
            messages.error(
                request,
                f"The size change for volume '{volume.name}' could not be applied and has been "
                f"reset to {restored_size} GB. Contact serve@scilifelab.se if you need more storage.",
            )
    # I think the way is to iterate over orm models of applications
    # and collect mappings from model path to app instances
    mount_paths_to_apps = defaultdict(list)
    orms_with_mount_paths = []
    for app_orm in APP_REGISTRY.iter_orm_models():
        if hasattr(app_orm, "mount_path"):
            orms_with_mount_paths.append(app_orm)
    apps_with_volumes = list(
        chain.from_iterable(
            orm.objects.get_app_instances_of_project(
                project=project,
                user=request.user,
                filter_func=Q(
                    volume__in=volumes,
                ),
            )
            for orm in orms_with_mount_paths
        )
    )
    volume__mountpath__to_app = {vol: defaultdict(set) for vol in volumes}
    for app in apps_with_volumes:
        volume__mountpath__to_app[app.volume][app.mount_path].add(app)
    for dct in volume__mountpath__to_app.values():
        dct.default_factory = None

    return render(request, template, locals())


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project_slug")),
    name="dispatch",
)
class UpdatePatternView(View):
    def validate(self, pattern):
        if pattern is None:
            return False

        _valid_patterns = [f"pattern-{x}" for x in range(1, 31)]

        return pattern in _valid_patterns

    def post(self, request, project_slug, *args, **kwargs):
        pattern = request.POST["pattern"]

        valid = self.validate(pattern)

        if valid:
            project = Project.objects.get(slug=project_slug)

            project.pattern = pattern

            project.save()

            return HttpResponse()

        return HttpResponseBadRequest()


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def change_description(request, project_slug):
    project = Project.objects.filter(
        Q(slug=project_slug),
        Q(owner=request.user) | Q(authorized=request.user) if not request.user.is_superuser else Q(),
    ).first()

    if request.method == "POST":
        name = request.POST.get("name", "")
        description = request.POST.get("description", "")
        if description != "":
            project.description = description
        else:
            project.description = None

        if name != "":
            project.name = name

        project.save()

        messages.success(
            request,
            "Project name or description successfully changed.",
        )

        log = ProjectLog(
            project=project,
            module="PR",
            headline="Project description",
            description="Changed description for project",
        )
        log.save()

    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
    )


def can_model_instance_be_deleted(field_name: str, instance: Model) -> bool:
    """
    Check if a model instance can be deleted by ensuring no app in APP_REGISTRY
    references it via the specified field.

    Args:
        field_name (str): The name of the field to check in APP_REGISTRY models.
        instance (Model): The model instance to check.

    Returns:
        bool: True if the instance can be safely deleted, False otherwise.
    """
    for app_orm in APP_REGISTRY.iter_orm_models():
        if hasattr(app_orm, field_name):
            queryset = app_orm.objects.filter(**{field_name: instance})
            if queryset.exists():
                return False
    return True


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def create_environment(request, project_slug):
    project = Project.objects.get(slug=project_slug)
    if not has_privileged_access(request.user, project):
        return HttpResponseForbidden()
    else:
        if request.method == "POST":
            # TODO: check input data
            name = request.POST.get("environment_name")
            repo = request.POST.get("environment_repository")
            image = request.POST.get("environment_image")
            app_pk = request.POST.get("environment_app")
            app = Apps.objects.get(pk=app_pk)
            environment = Environment(
                name=name,
                slug=name,
                project=project,
                repository=repo,
                image=image,
                app=app,
            )
            environment.save()
            messages.success(
                request,
                "Environment successfully created.",
            )
    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
    )


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def delete_environment(request, project_slug):
    project = Project.objects.get(slug=project_slug)
    if not has_privileged_access(request.user, project):
        return HttpResponseForbidden()
    else:
        if request.method == "POST":
            pk = request.POST.get("environment_pk")
            environment = Environment.objects.get(pk=pk, project=project)

            can_environment_be_deleted = can_model_instance_be_deleted("environment", environment)

            if can_environment_be_deleted:
                environment.delete()
                messages.success(
                    request,
                    "Environment successfully deleted.",
                )
            else:
                messages.error(
                    request,
                    "Environment cannot be deleted because it is currently used by at least one app \
                        (can also be a deleted app).",
                )
    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
    )


# Requests are fixed server-side.
FLAVOR_RESOURCES = {
    "CPU": {"field": "cpu_lim", "unit": "m", "request": 200},
    "Memory": {"field": "mem_lim", "unit": "Gi", "request": 0.5},
    "Ephemeral storage": {"field": "ephmem_lim", "unit": "Mi", "request": 200},
}


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def create_flavor(request, project_slug):
    project = Project.objects.get(slug=project_slug)
    if not has_privileged_access(request.user, project):
        return HttpResponseForbidden()
    else:
        if request.method == "POST":
            logger.info(request.POST)
            name = (request.POST.get("flavor_name") or "").strip()
            limits = {
                resource: (request.POST.get(spec["field"]) or "").strip() for resource, spec in FLAVOR_RESOURCES.items()
            }

            # Default to 0 (no GPU) when blank or invalid.
            def _parse_gpu(raw):
                try:
                    return max(int(raw), 0)
                except (TypeError, ValueError):
                    return 0

            # Kubernetes requires request == limit for nvidia.com/gpu.
            gpu_req = _parse_gpu(request.POST.get("gpu_req"))

            problems = [
                problem
                for resource, spec in FLAVOR_RESOURCES.items()
                if (
                    problem := validate_limit_not_below_request(
                        resource, limits[resource], spec["request"], spec["unit"]
                    )
                )
            ]

            if not name:
                problems.insert(0, "Name: please name the hardware option.")

            if problems:
                messages.error(request, "Hardware option was not created. " + " ".join(problems))
                settings_url = reverse("projects:settings", kwargs={"project_slug": project.slug})
                return HttpResponseRedirect(f"{settings_url}?tab=flavors")

            amounts = {resource: f"{limits[resource]}{spec['unit']}" for resource, spec in FLAVOR_RESOURCES.items()}
            requests = {resource: f"{spec['request']}{spec['unit']}" for resource, spec in FLAVOR_RESOURCES.items()}

            flavor = Flavor(
                name=name,
                project=project,
                cpu_req=requests["CPU"],
                mem_req=requests["Memory"],
                ephmem_req=requests["Ephemeral storage"],
                cpu_lim=amounts["CPU"],
                mem_lim=amounts["Memory"],
                ephmem_lim=amounts["Ephemeral storage"],
                gpu_req=gpu_req,
                gpu_lim=gpu_req,
            )
            flavor.save()
            messages.success(
                request,
                "Hardware option successfully created.",
            )
    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
    )


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def delete_flavor(request, project_slug):
    project = Project.objects.get(slug=project_slug)
    if not has_privileged_access(request.user, project):
        return HttpResponseForbidden()
    else:
        if request.method == "POST":
            project = Project.objects.get(slug=project_slug)
            pk = request.POST.get("flavor_pk")
            flavor = Flavor.objects.get(pk=pk, project=project)

            can_flavor_be_deleted = can_model_instance_be_deleted("flavor", flavor)

            if can_flavor_be_deleted:
                flavor.delete()
                messages.success(
                    request,
                    "Hardware option successfully deleted.",
                )
            else:
                messages.error(
                    request,
                    "Hardware option cannot be deleted because it is currently used by at least one app \
                        (can also be a deleted app).",
                )

    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
    )


class ProjectStatusView(CachedProjectPermissionRequiredMixin):
    def get(self, request, project_slug):
        project = Project.objects.get(slug=project_slug)

        return JsonResponse({"status": project.status})


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project_slug")),
    name="dispatch",
)
class GrantAccessToProjectView(View):
    def post(self, request, project_slug):
        selected_username = request.POST["selected_user"].lower().strip()
        qs = User.objects.filter(username=selected_username)

        if len(qs) == 1:
            selected_user = qs[0]
            project = Project.objects.get(slug=project_slug)

            if selected_user.id == project.owner.id:
                messages.error(
                    request, "You cannot give access to the project owner. The owner already has access to the project."
                )
                return HttpResponseRedirect(f"/projects/{project_slug}/settings/?tab=access")

            project.authorized.add(selected_user)
            assign_perm("can_view_project", selected_user, project)
            invalidate_project_permission(selected_user.id, project.slug, "can_view_project")

            project_uri = f"{request.get_host()}/projects/{project.slug}"
            # The backslash below is used to ignore a newline
            email_body_plain = f"""\
                Dear {selected_user.first_name},

                {request.user.username} added you to the project {project.name} on SciLifeLab Serve
                (https://{django_settings.DOMAIN}).
                You can now view the project here: https://{project_uri}.
                If you have any questions get in touch with us at serve@scilifelab.se

                Kind regards,
                The SciLifeLab Serve team
                """

            email_body_html = render_to_string(
                "projects/emails/added_to_project.html",
                {
                    "added_username": selected_user.first_name,
                    "owner_username": request.user.username,
                    "project_name": project.name,
                    "project_uri": project_uri,
                },
            )

            try:
                # Notify user via email
                send_email_task(
                    subject="You have been added to a project on SciLifeLab Serve",
                    message=email_body_plain,
                    html_message=email_body_html,
                    recipient_list=[selected_username],
                    reply_to=[django_settings.REPLY_TO_EMAIL],
                )

            except Exception as err:
                logger.exception(f"Unable to send email to user: {str(err)}", exc_info=True)

            log = ProjectLog(
                project=project,
                module="PR",
                headline="New members",
                description="1 new members have been added to the Project",
            )

            log.save()

        return HttpResponseRedirect(f"/projects/{project_slug}/settings/?tab=access")


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project_slug")),
    name="dispatch",
)
class UpdatePrivilegedAccessView(View):
    """Let the owner or an admin extend a privileged user's rights to this project.

    The target must already be a project member and a privileged user.
    """

    def post(self, request, project_slug):
        project = get_object_or_404(Project, slug=project_slug)

        if project.owner_id != request.user.pk and not request.user.is_superuser:
            return HttpResponseForbidden()

        selected_username = request.POST.get("selected_user", "").lower().strip()
        action = request.POST.get("action")

        selected_user = User.objects.filter(username=selected_username).first()
        redirect_to = HttpResponseRedirect(f"/projects/{project_slug}/settings/?tab=access")

        if selected_user is None or selected_user.id == project.owner_id:
            messages.error(request, "Could not update privileged access for that user.")
            return redirect_to

        if selected_user not in project.authorized.all():
            messages.error(request, f"{selected_username} needs access to this project first.")
            return redirect_to

        if not is_privileged_user(selected_user):
            messages.error(
                request,
                f"{selected_username} is not a privileged user, so this would have no effect. "
                "Contact serve@scilifelab.se to have them made a privileged user.",
            )
            return redirect_to

        if action == "grant":
            project.privileged_users.add(selected_user)
            headline = "Privileged access granted"
            messages.success(request, f"{selected_username} can now use their privileged rights here.")
        elif action == "revoke":
            project.privileged_users.remove(selected_user)
            headline = "Privileged access revoked"
            messages.success(request, f"{selected_username} can no longer use their privileged rights here.")
        else:
            messages.error(request, "Could not update privileged access for that user.")
            return redirect_to

        ProjectLog(
            project=project,
            module="PR",
            headline=headline,
            description=f"Privileged access for {selected_username} updated by {request.user.username}",
        ).save()

        return redirect_to


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project_slug")),
    name="dispatch",
)
class RevokeAccessToProjectView(View):
    def valid_request(self, selected_username, user, project):
        if project.owner.id != user.id and not user.is_superuser:
            return [False, None]

        qs = User.objects.filter(username=selected_username)

        if len(qs) != 1:
            return [False, None]

        selected_user = qs[0]

        if selected_user.id == project.owner.id:
            return [False, None]

        if selected_user not in project.authorized.all():
            return [False, None]

        return [True, selected_user]

    def post(self, request, project_slug):
        selected_username = request.POST["selected_user"]
        project = Project.objects.get(slug=project_slug)

        valid_request, selected_user = self.valid_request(
            selected_username,
            request.user,
            project,
        )

        if not valid_request:
            return HttpResponseBadRequest()

        project.authorized.remove(selected_user)
        remove_perm("can_view_project", selected_user, project)
        invalidate_project_permission(selected_user.id, project.slug, "can_view_project")

        log = ProjectLog(
            project=project,
            module="PR",
            headline="Removed project members",
            description="One of the members has been removed from the project",
        )

        log.save()

        return HttpResponseRedirect(
            reverse(
                "projects:settings",
                kwargs={"project_slug": project_slug},
            )
        )


@login_required
def project_templates(request):
    user_can_create = Project.objects.user_can_create(request.user)
    if not user_can_create:
        return HttpResponseForbidden()
    template = "projects/project_templates.html"
    templates = ProjectTemplate.objects.filter(enabled=True).order_by("slug", "-revision").distinct("slug")
    media_url = django_settings.MEDIA_URL
    return render(request, template, locals())


class CreateProjectView(View):
    template_name = "projects/project_create.html"

    def get(self, request):
        user_can_create = Project.objects.user_can_create(request.user)
        if not user_can_create:
            return HttpResponseForbidden()

        pre_selected_template = request.GET.get("template")

        arr = ProjectTemplate.objects.filter(name=pre_selected_template)

        template = arr[0] if len(arr) > 0 else None

        context = {
            "template": template,
        }

        return render(
            request=request,
            context=context,
            template_name=self.template_name,
        )

    def post(self, request, *args, **kwargs):
        user_can_create = Project.objects.user_can_create(request.user)
        if not user_can_create:
            return HttpResponseForbidden()
        success = True

        template_id = request.POST.get("template_id")
        project_template = ProjectTemplate.objects.get(pk=template_id)

        name = request.POST.get("name", "default")[:200]
        description = request.POST.get("description", "")

        # Ensure that the project name is not emoty or just whitespace
        if not name.strip():
            pre_selected_template = request.GET.get("template")
            template = ProjectTemplate.objects.filter(name=pre_selected_template).first()
            context = {"template": template}
            logger.error("Cannot create a project because the name input is empty or contains only whitespace.")

            messages.error(
                request,
                "Project name cannot be empty or contain only whitespace.",
            )

            return render(request, self.template_name, context)

        # Ensure no duplicate project name for the regular user
        project_name_already_exists = (
            Project.objects.filter(
                owner=request.user,
                name=name,
            )
            .exclude(status="deleted")
            .exists()
        )

        if project_name_already_exists and not request.user.is_superuser:
            pre_selected_template = request.GET.get("template")
            template = ProjectTemplate.objects.filter(name=pre_selected_template).first()
            context = {"template": template}
            logger.error("A project with name '" + name + "' already exists.")

            messages.error(
                request,
                "Project cannot be created because a project with name '" + name + "' already exists.",
            )

            return render(request, self.template_name, context)

        # Try to create database project object.
        try:
            project = Project.objects.create_project(
                name=name,
                owner=request.user,
                description=description.strip(),
                status="created",
                project_template=project_template,
            )
        except ProjectLimitReachedException:
            logger.warning("Project limit reached while creating project for user %s.", request.user.pk)
            return HttpResponseForbidden()

        try:
            # Create resources from the chosen template

            create_resources_from_template.delay(request.user.username, project.slug, project_template.template)

        except ProjectCreationException:
            logger.error("Could not create project resources")
            success = False

        if not success:
            project.delete()
        else:
            l1 = ProjectLog(
                project=project,
                module="PR",
                headline="Project created",
                description=f"Created project {project.name}",
            )
            l1.save()

            l2 = ProjectLog(
                project=project,
                module="PR",
                headline="Getting started",
                description=f"Getting started with project {project.name}",
            )
            l2.save()

        next_page = request.POST.get("next", f"/projects/{project.slug}")

        return HttpResponseRedirect(next_page)


@method_decorator(
    permission_required_or_403("can_view_project", (Project, "slug", "project_slug")),
    name="dispatch",
)
class DetailsView(View):
    template_name = "projects/overview.html"

    def get(self, request, project_slug):
        project = Project.objects.get(slug=project_slug)

        if request.user.is_superuser and project.status == "deleted":
            return HttpResponse("This project has been deleted by the user.")

        resources = []
        app_ids = []
        if request.user.is_superuser:
            categories = AppCategories.objects.all().order_by("-priority")
        else:
            categories = AppCategories.objects.all().exclude(slug__in=["admin-apps"]).order_by("-priority")

        for category in categories:
            # Get all subclasses of Base

            instances_per_category_list = []
            for orm_model in APP_REGISTRY.iter_orm_models():
                # Filter instances of each subclass by project, user and status.
                # See the get_app_instances_of_project_filter method in base.py

                queryset_per_category = orm_model.objects.get_app_instances_of_project(
                    user=request.user, project=project, filter_func=Q(app__category__slug=category.slug)
                )

                if queryset_per_category:
                    # SS-1071 Added check for app_ids and instances_per_category
                    # to avoid duplicates (e.g in case of shinyapps)
                    # Draft apps are never deployed, so there is no status to poll for them.
                    app_ids += [
                        obj.id
                        for obj in queryset_per_category
                        if obj.id not in app_ids and obj.latest_user_action != "Draft"
                    ]
                    instances_per_category_list.extend(
                        [instance for instance in queryset_per_category if instance not in instances_per_category_list]
                    )

            # Filter the available apps specified in the project template
            available_apps = [app.pk for app in project.project_template.available_apps.all()]

            apps_per_category = (
                Apps.objects.filter(category=category, user_can_create=True, pk__in=available_apps)
                .order_by("slug", "-revision")
                .distinct("slug")
            )

            resources.append(
                {
                    "title": category.name,
                    "instances": instances_per_category_list,
                    "apps": apps_per_category,
                    "timezone": "Europe/Stockholm Timezone",
                }
            )

        context = {"resources": resources, "project": project, "app_ids": app_ids, "user": request.user}

        return render(
            request=request,
            context=context,
            template_name=self.template_name,
        )


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def delete(request, project_slug):
    next_page = request.GET.get("next", "/projects/")

    if not request.user.is_superuser:
        users = User.objects.filter(username=request.user)

        if len(users) != 1:
            return HttpResponseBadRequest()

        owner = users[0]

        projects = Project.objects.filter(owner=owner, slug=project_slug)

        if len(projects) != 1:
            return HttpResponseForbidden()

        project = projects[0]
    else:
        project = Project.objects.filter(slug=project_slug).first()

    # Check if project contains apps before deletion.
    # Prevent deletion of projects that have apps.
    if not request.user.is_superuser:
        has_serve_develop_apps = False
        for app_orm in APP_REGISTRY.iter_orm_models():
            # Check for any active serve or developer apps
            apps_in_project = app_orm.objects.filter(
                project=project, deleted_on__isnull=True, app__category__slug__in=["serve", "develop"]
            )

            if apps_in_project.exists():
                logger.info(f"Found {apps_in_project.count()} serve/develop apps in project {project_slug}")
                has_serve_develop_apps = True
                break

        if has_serve_develop_apps:
            messages.error(request, "Cannot delete a project that contains apps.")
            return HttpResponseRedirect(f"/projects/{project_slug}")

    logger.info("SCHEDULING DELETION OF ALL INSTALLED APPS")
    # remove permissions to see this project
    users_with_permission = get_users_with_perms(project)
    for user in users_with_permission:
        remove_perm("can_view_project", user, project)
        invalidate_project_permission(user.id, project.slug, "can_view_project")
    # set the status to 'deleted'
    project.status = "deleted"
    project.save()
    delete_project.delay(project.pk)

    return HttpResponseRedirect(next_page)


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def request_storage(request, project_slug, volume_id):
    """Handle storage increase requests for a volume."""
    project = get_object_or_404(Project, slug=project_slug)
    volume = get_object_or_404(VolumeInstance, id=volume_id, project=project)

    if request.method == "GET":
        # Return the modal form
        return render(
            request, "projects/partials/settings/storage_request_modal.html", {"project": project, "volume": volume}
        )

    elif request.method == "POST":
        requested_size = request.POST.get("requested_size")
        request_reason_type = request.POST.get("request_reason_type")
        request_reason = request.POST.get("request_reason", "")

        if not requested_size or not request_reason_type:
            return render(
                request,
                "projects/partials/settings/storage_request_modal.html",
                {
                    "project": project,
                    "volume": volume,
                    "error": "Please provide both the requested size and reason type.",
                },
            )

        # If reason type is 'other', custom reason is required
        if request_reason_type == "other" and not request_reason:
            return render(
                request,
                "projects/partials/settings/storage_request_modal.html",
                {
                    "project": project,
                    "volume": volume,
                    "error": "Please provide a custom reason when selecting 'Other'.",
                },
            )

        # Map reason type to full text for predefined reasons
        reason_mapping = {
            "project_requirements": "Project requirements increased",
            "tissuumaps": "I require more storage for TissUUmaps",
            "future_needs": "I will need more data in the future",
        }

        # Use mapped reason or custom reason
        final_reason = reason_mapping.get(request_reason_type, request_reason)

        try:
            requested_size = int(requested_size)
            if requested_size < 1:
                raise ValueError()
        except ValueError:
            return render(
                request,
                "projects/partials/settings/storage_request_modal.html",
                {"project": project, "volume": volume, "error": "Requested size must be no less than 1 GB."},
            )

        # Prepare email content
        context = {
            "user": request.user,
            "project": project,
            "volume": volume,
            "requested_size": requested_size,
            "request_reason": final_reason,
            "current_size": volume.size,
        }

        email_subject = f"Storage Increase Request - Project: {project.name}"
        email_body = render_to_string("projects/emails/storage_request_email.txt", context)

        try:
            send_email_task.delay(
                subject=email_subject,
                message=email_body,
                recipient_list=[django_settings.ADMIN_EMAIL],
                from_email=django_settings.EMAIL_FROM,
            )
            return HttpResponse(
                '<div class="alert alert-success" role="alert">'
                "Your storage increase request has been submitted successfully."
                "</div>"
            )
        except Exception as err:
            logger.error(f"Failed to send storage request email: {str(err)}", exc_info=True)
            return render(
                request,
                "projects/partials/settings/storage_request_modal.html",
                {
                    "project": project,
                    "volume": volume,
                    "error": "Failed to submit your request. Please try again later.",
                },
            )

    return HttpResponseBadRequest()


def _build_volume_redeploy_form(volume: VolumeInstance, project: Project):
    """Build the VolumeForm used to redeploy a resized volume."""

    from apps.forms.volumes import VolumeForm

    form_data = {
        "name": volume.name,
        "size": volume.size,
        "subdomain": volume.subdomain.subdomain if volume.subdomain else "",
    }

    return VolumeForm(data=form_data, instance=volume, project_pk=project.pk)


def _redeploy_volume(form, project: Project, volume: VolumeInstance) -> None:
    """Redeploy a volume so the cluster picks up its new size."""

    from apps.helpers import create_instance_from_form

    create_instance_from_form(form=form, project=project, app_slug="volumeK8s", app_id=volume.pk, force_redeploy=True)


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def increase_volume_size(request: HttpRequest, project_slug: str, volume_id: int) -> HttpResponse:
    """Increase volume size to 5GB."""
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST method is allowed")

    project = get_object_or_404(Project, slug=project_slug)
    volume = get_object_or_404(VolumeInstance, id=volume_id, project=project)

    if volume.size >= 5:
        return JsonResponse({"error": "Volume size is already 5GB or larger"}, status=400)

    # Update volume size
    original_size = volume.size
    volume.size = 5
    volume.save()

    form = _build_volume_redeploy_form(volume, project)

    if form.is_valid():
        try:
            _redeploy_volume(form, project, volume)
            return JsonResponse({"message": "Volume size increased to 5GB and redeployment initiated"})
        except Exception as e:
            volume.size = original_size
            volume.save()
            logger.error(f"Failed to redeploy volume after size increase: {str(e)}")
            return JsonResponse(
                {"error": "Failed to increase volume size. Please try again or contact support."},
                status=500,
            )
    else:
        logger.error(f"Invalid form data for volume redeployment: {form.errors}")
        return JsonResponse({"error": "Failed to increase volume size due to invalid data"}, status=500)


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def update_volume_size(request: HttpRequest, project_slug: str, volume_id: int) -> HttpResponse:
    """Resize a volume. Only Admins and privileged users can do this."""
    if request.method != "POST":
        return HttpResponseBadRequest("Only POST method is allowed")

    project = get_object_or_404(Project, slug=project_slug)
    volume = get_object_or_404(VolumeInstance, id=volume_id, project=project)

    if not has_privileged_access(request.user, project):
        return HttpResponseForbidden()

    form = VolumeResizeForm(request.POST, current_size=volume.size)
    if not form.is_valid():
        errors = form.errors.get("size") or ["Invalid size."]
        message = " ".join(str(error) for error in errors)
        messages.error(request, message)

        return JsonResponse({"error": message}, status=400)

    original_size = volume.size
    volume.size = form.cleaned_data["size"]
    volume.previous_size = original_size
    volume.save()

    redeploy_form = _build_volume_redeploy_form(volume, project)

    if not redeploy_form.is_valid():
        volume.size = original_size
        volume.previous_size = None
        volume.save()
        logger.error(f"Invalid form data for volume redeployment: {redeploy_form.errors}")
        messages.error(request, "Could not update the volume size. Please try again or contact support.")

        return JsonResponse({"error": "Failed to update volume size due to invalid data"}, status=500)

    try:
        _redeploy_volume(redeploy_form, project, volume)
    except Exception as e:
        volume.size = original_size
        volume.previous_size = None
        volume.save()
        logger.error(f"Failed to redeploy volume after size change: {str(e)}")
        messages.error(request, "Could not update the volume size. Please try again or contact support.")

        return JsonResponse(
            {"error": "Failed to update volume size. Please try again or contact support."},
            status=500,
        )

    messages.success(
        request,
        f"Requested a resize of volume '{volume.name}' from {original_size} GB to {volume.size} GB. "
        "The cluster applies this in the background. Reload this page to see whether it succeeded.",
    )

    return JsonResponse({"message": f"Volume size updated to {volume.size} GB and redeployment initiated"})


@login_required
@permission_required_or_403("can_view_project", (Project, "slug", "project_slug"))
def update_storage_settings(request, project_slug):
    project = get_object_or_404(Project, slug=project_slug)

    volumes = VolumeInstance.objects.filter(project=project).prefetch_related("mount_paths")

    if request.method == "POST":
        for vol in volumes:
            # Each volume sends multiple inputs named paths_<volume.id>
            raw_paths = request.POST.getlist(f"paths_{vol.id}")
            # normalize: strip, drop empties, dedupe while preserving order
            seen = set()
            paths = []
            for p in (rp.strip().rstrip("/").lower().replace(" ", "") for rp in raw_paths):
                if p and p not in seen:
                    seen.add(p)
                    paths.append(p)

            # compute current vs desired
            existing = list(vol.mount_paths.values_list("mount_path", flat=True))
            to_delete = set(existing) - set(paths)
            to_create = [p for p in paths if p not in existing]
            logger.info(f"Going to create mount paths: {to_create}, delete: {to_delete} for volume {vol.name}")

            error = ""
            for p in to_create:
                if not p.startswith(("/home", "/srv")):
                    error = f'Path {p} must start with "/home" or "/srv"'
                    break

            if error:
                messages.error(request, error)
                break

            if to_delete:
                PersistentVolumeMountPath.objects.filter(
                    volume=vol, mount_path__in=to_delete, is_default=False
                ).delete()
            if to_create:
                PersistentVolumeMountPath.objects.bulk_create(
                    [PersistentVolumeMountPath(volume=vol, mount_path=p) for p in to_create],
                    ignore_conflicts=True,  # harmless if unique_together added later
                )
        else:
            messages.success(request, "Storage settings saved.")

    # GET: render the form
    return HttpResponseRedirect(
        reverse(
            "projects:settings",
            kwargs={"project_slug": project.slug},
        )
        + "?tab=storage",
    )
