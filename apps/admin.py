from datetime import datetime

from django.contrib import admin, messages
from django.core.exceptions import ValidationError
from django.db.models.query import QuerySet
from django.http import HttpResponse
from django.http.request import HttpRequest
from django.utils import timezone

from apps.app_registry import APP_REGISTRY
from apps.constants import AppActionOrigin
from apps.harbor import reset_image_resolution
from projects.models import PersistentVolumeMountPath
from studio.utils import get_logger

from .helpers import (
    export_k8s_values_to_yaml,
    get_URI,
    reset_k8s_user_app_status_for_deployment,
    set_linkonly_reminder_date,
)
from .models import (
    AppCategories,
    Apps,
    AppStatus,
    BackgroundTask,
    BaseAppInstance,
    CustomAppInstance,
    DashInstance,
    DepictioInstance,
    FilemanagerInstance,
    GradioInstance,
    JupyterInstance,
    K8sUserAppStatus,
    MLFlowInstance,
    NetpolicyInstance,
    RStudioInstance,
    ShinyInstance,
    StreamlitInstance,
    Subdomain,
    TissuumapsInstance,
    VolumeInstance,
    VSCodeInstance,
)
from .tasks import delete_resource, deploy_resource

logger = get_logger(__name__)


def schedule_redeploy(instance):
    """Refresh an app instance's k8s values and schedule a forced helm redeploy."""
    reset_image_resolution(instance)
    instance.set_k8s_values()
    instance.url = get_URI(instance)
    instance.latest_user_action = "Changing"
    instance.save(update_fields=["k8s_values", "url", "latest_user_action"])
    reset_k8s_user_app_status_for_deployment(instance)

    deploy_resource.delay(instance.serialize(), force_redeploy=True)


@admin.register(AppStatus)
class AppStatusAdmin(admin.ModelAdmin):
    list_display = (
        "status",
        "time",
    )
    list_filter = ["status", "time"]


@admin.register(Apps)
class AppsAdmin(admin.ModelAdmin):
    list_display = (
        "name",
        "user_can_create",
        "user_can_edit",
        "user_can_delete",
        "user_can_see_secrets",
        "slug",
    )
    list_filter = ("user_can_create",)


@admin.register(K8sUserAppStatus)
class K8sUserAppStatusAdmin(admin.ModelAdmin):
    list_display = (
        "status",
        "time",
    )
    list_filter = ["status", "time"]


class BaseAppAdmin(admin.ModelAdmin):
    exclude = ("environment_variables", "environment_secret_imports")

    project_scoped_fields = {
        "subdomain": "project_id",
        "flavor": "project_id",
        "volume": "project_id",
        "mount_path": "volume__project_id",
        "environment": "project_id",
    }
    search_fields = (
        "name",
        "owner__username",
        "project__name",
        "subdomain__subdomain",
        "k8s_user_app_status__status",
        "chart",
    )
    list_display = (
        "name",
        "display_owner",
        "display_project",
        "display_status",
        "display_subdomain",
        "chart",
        "upload_size",
    )
    readonly_fields = ("id", "created_on", "updated_on")
    list_filter = ["owner", "project", "k8s_user_app_status__status", "chart"]
    actions = [
        "deploy_resources",
        "delete_resources",
        "export_values_yaml",
        "set_linkonly_reminder_dates",
    ]

    def get_queryset(self, request):
        """Fetch related objects used by list_display in the same query to avoid N+1 queries."""
        return (
            super().get_queryset(request).select_related("owner", "project", "app", "subdomain", "k8s_user_app_status")
        )

    def _related_object_id(self, request, obj, field_name):
        """Get a related object ID from the form or saved object."""
        selected_id = request.POST.get(field_name) or request.GET.get(field_name)
        if not selected_id:
            return getattr(obj, f"{field_name}_id", None) if obj else None

        related_model = self.model._meta.get_field(field_name).remote_field.model
        try:
            return related_model._meta.pk.to_python(selected_id)
        except (TypeError, ValueError, ValidationError):
            return None

    def get_form(self, request, obj=None, **kwargs):
        """Limit related field choices to the selected project."""
        form = super().get_form(request, obj, **kwargs)
        project_id = self._related_object_id(request, obj, "project")
        if not project_id:
            return form

        app_id = self._related_object_id(request, obj, "app")
        app_slug = Apps.objects.filter(pk=app_id).values_list("slug", flat=True).first() if app_id else None

        for field_name, project_lookup in self.project_scoped_fields.items():
            form_field = form.base_fields.get(field_name)
            if form_field is None or not hasattr(form_field, "queryset"):
                continue

            filters = {project_lookup: project_id}
            if field_name == "environment" and app_slug:
                filters["app__slug"] = app_slug

            form_field.queryset = form_field.queryset.filter(**filters)

        return form

    def save_related(self, request: HttpRequest, form, formsets, change):
        """
        Change 'k8s_values' when 'access' is changed and display a message prompting the admin user
        to redeploy.
        """
        super().save_related(request, form, formsets, change)
        obj = form.instance
        if change and hasattr(obj, "access") and "access" in form.changed_data:
            obj.set_k8s_values()
            obj.save(update_fields=["k8s_values"])
            self.message_user(
                request,
                f"Access changed to '{obj.access}'. 'k8s_values' were updated, "
                "but the change is NOT applied on the cluster until you run "
                "'(Re)deploy resources'.",
                messages.WARNING,
            )

    @admin.display(description="Status")
    def display_status(self, obj):
        try:
            return obj.get_app_status()
        except Exception as err:
            logger.warn("Error getting app status: %s", err)
            return "No status"

    @admin.display(description="Subdomain")
    def display_subdomain(self, obj):
        subdomain_object = obj.subdomain
        if subdomain_object:
            return subdomain_object.subdomain
        else:
            "No Subdomain"

    @admin.display(description="Owner")
    def display_owner(self, obj):
        return obj.owner.username

    @admin.display(description="Project")
    def display_project(self, obj):
        return obj.project.name

    @admin.display(description="Volumes")
    def display_volumes(self, obj):
        if obj.volume is None:
            return "No Volumes"
        elif isinstance(obj.volume, QuerySet):
            return [volume.name for volume in obj.volume.all()]
        else:
            return obj.volume.name

    @admin.action(description="(Re)deploy resources")
    def deploy_resources(self, request, queryset):
        scheduled_count = 0

        for instance in queryset:
            schedule_redeploy(instance)
            scheduled_count += 1

        if scheduled_count:
            self.message_user(
                request,
                f"Scheduled {scheduled_count} apps for redeployment.",
                messages.SUCCESS,
            )

    @admin.action(description="Delete resources")
    def delete_resources(self, request, queryset):
        success_count = 0
        failure_count = 0

        for instance in queryset:
            model_class = APP_REGISTRY.get_orm_model(instance.app.slug)
            if model_class is not None and not isinstance(instance, model_class):
                instance = model_class.objects.get(pk=instance.pk)

            update_fields = ["latest_user_action", "deleted_on", "k8s_values"]
            if hasattr(instance, "access"):
                instance.access = "private"
                update_fields.append("access")

            instance.set_k8s_values()
            # Set latest_user_action to Deleting
            # This hides the app from the user UI
            instance.latest_user_action = "Deleting"
            instance.deleted_on = timezone.now()
            instance.save(update_fields=update_fields)
            delete_resource.delay(instance.serialize(), AppActionOrigin.USER.value)
            info_dict = instance.info
            if info_dict:
                success = info_dict["helm"].get("success", False)
                if success:
                    success_count += 1
                else:
                    failure_count += 1
            else:
                failure_count += 1

        if success_count:
            self.message_user(request, f"{success_count} apps successfully deleted.", messages.SUCCESS)
        if failure_count:
            self.message_user(
                request,
                f"Failed to delete {failure_count} apps. Check logs for details.",
                messages.ERROR,
            )

    @admin.action(description="Set new dates for reminders of Link permission apps")
    def set_linkonly_reminder_dates(self, request, queryset):
        """
        Sets the reminder date for the selected apps with Link permission (access) to some time in the
        future as defined in set_linkonly_reminder_date()
        """
        linkonly_changed_count = 0

        for instance in queryset:
            if (
                instance.latest_user_action not in ["Deleting", "SystemDeleting"]
                and hasattr(instance, "access")
                and instance.access == "link"
            ):
                set_linkonly_reminder_date(instance)
                linkonly_changed_count += 1
                instance.save(update_fields=["reminder_date_linkonly_privacy"])

        if linkonly_changed_count:
            self.message_user(
                request,
                f"Successfully set new reminder dates for {linkonly_changed_count} apps with Link permission.",
                messages.SUCCESS,
            )
        else:
            self.message_user(
                request,
                "There was not a single app with Link permission among the selected apps.",
                messages.ERROR,
            )

    @admin.action(description="Export values as YAML")
    def export_values_yaml(self, request, queryset):
        """
        Export k8s_values for selected app instances as YAML files.
        For multiple instances, creates a single YAML file with all values.
        """
        if not queryset.exists():
            self.message_user(request, "No app instances selected.", messages.WARNING)
            return

        timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")

        try:
            yaml_content = export_k8s_values_to_yaml(queryset)
        except ValueError as e:
            logger.error(f"Error exporting values to YAML: {e}")
            self.message_user(request, str(e), messages.ERROR)
            return

        # Create HTTP response with YAML content
        response = HttpResponse(yaml_content, content_type="application/x-yaml")

        # Set filename based on number of instances
        if queryset.count() == 1:
            instance = queryset.first()
            filename = f"{instance.name}_{instance.id}_values_{timestamp}.yaml"
        else:
            filename = f"app_instances_values_{timestamp}.yaml"

        response["Content-Disposition"] = f'attachment; filename="{filename}"'

        self.message_user(
            request,
            f"Exported {queryset.count()} app instance(s) values as YAML.",
            messages.SUCCESS,
        )

        return response


@admin.register(BaseAppInstance)
class BaseAppInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("display_app_type",)

    @admin.display(description="App type")
    def display_app_type(self, obj):
        return obj.app.name


@admin.register(RStudioInstance)
class RStudioInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("access", "display_volumes")


@admin.register(VSCodeInstance)
class VSCodeInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("access", "display_volumes")


@admin.register(JupyterInstance)
class JupyterInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("access", "display_volumes")


class VolumeMountPathsInline(admin.StackedInline):
    model = PersistentVolumeMountPath
    extra = 0
    show_change_link = True
    can_delete = True
    verbose_name = "Volume Mount Path"


@admin.register(VolumeInstance)
class VolumeInstanceAdmin(BaseAppAdmin):
    inlines = (VolumeMountPathsInline,)
    list_display = BaseAppAdmin.list_display + ("display_size",)

    @admin.display(description="Size")
    def display_size(self, obj):
        return f"{str(obj.size)} GB"


@admin.register(NetpolicyInstance)
class NetpolicyInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display


@admin.register(DashInstance)
class DashInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("image",)
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(MLFlowInstance)
class MLFlowAppInstanceAdmin(BaseAppAdmin):
    # list any fields that you want be listed in the admin pannel.
    list_display = BaseAppAdmin.list_display


@admin.register(CustomAppInstance)
class CustomAppInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + (
        "display_volumes",
        "image",
        "port",
        "user_id",
    )
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(ShinyInstance)
class ShinyInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + (
        "display_volumes",
        "image",
        "port",
    )
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(TissuumapsInstance)
class TissuumapsInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + ("display_volumes",)
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(FilemanagerInstance)
class FilemanagerInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + (
        "display_volumes",
        "persistent",
    )


@admin.register(GradioInstance)
class GradioInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + (
        "display_volumes",
        "image",
        "port",
        "user_id",
    )
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(StreamlitInstance)
class StreamlitInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display + (
        "display_volumes",
        "image",
        "port",
        "user_id",
    )
    list_filter = BaseAppAdmin.list_filter + [
        "access",
    ]


@admin.register(Subdomain)
class SubdomainAdmin(admin.ModelAdmin):
    list_display = (
        "subdomain",
        "custom_domain",
        "project__name",
    )
    search_fields = ("subdomain", "custom_domain", "project__name")
    list_filter = ("subdomain", "project")

    def save_model(self, request, obj, form, change):
        super().save_model(request, obj, form, change)
        if "custom_domain" not in form.changed_data:
            return

        # Deleted apps can still reference their subdomain; never redeploy those.
        base_instance = (
            BaseAppInstance.objects.get_app_instances_not_deleted().filter(subdomain=obj).select_related("app").first()
        )
        if base_instance is None:
            self.message_user(
                request,
                f"No running app uses subdomain {obj.subdomain}; the custom domain applies on its next deployment.",
                messages.WARNING,
            )
            return

        # Resolve the concrete app type so its own get_k8s_values() is used.
        from .app_registry import APP_REGISTRY

        model_class = APP_REGISTRY.get_orm_model(base_instance.app.slug)
        instance = model_class.objects.get(pk=base_instance.pk) if model_class else base_instance
        schedule_redeploy(instance)
        self.message_user(
            request,
            f"Scheduled redeployment of {obj.subdomain} to apply the custom domain change.",
            messages.SUCCESS,
        )


@admin.register(DepictioInstance)
class DepictioInstanceAdmin(BaseAppAdmin):
    list_display = BaseAppAdmin.list_display


@admin.register(BackgroundTask)
class BackgroundTaskAdmin(admin.ModelAdmin):
    list_display = (
        "id",
        "task_name",
        "display_app",
        "status",
        "is_critical",
        "execution_order",
        "retry_count",
        "created_at",
    )
    list_filter = ("status", "task_type", "is_critical", "created_at")
    search_fields = ("task_name", "app_instance__name", "error_message")
    readonly_fields = (
        "created_at",
        "started_at",
        "completed_at",
        "celery_task_id",
        "result_data",
    )
    ordering = ("-created_at",)

    @admin.display(description="App Instance")
    def display_app(self, obj):
        return f"{obj.app_instance.name} ({obj.app_instance.app.slug})"

    fieldsets = (
        (
            "Task Information",
            {
                "fields": (
                    "app_instance",
                    "task_name",
                    "task_type",
                    "execution_order",
                )
            },
        ),
        (
            "Status",
            {
                "fields": (
                    "status",
                    "is_critical",
                    "error_message",
                )
            },
        ),
        (
            "Retry Configuration",
            {
                "fields": (
                    "retry_count",
                    "max_retries",
                )
            },
        ),
        (
            "Timing",
            {
                "fields": (
                    "created_at",
                    "started_at",
                    "completed_at",
                )
            },
        ),
        (
            "Results",
            {
                "fields": (
                    "result_data",
                    "celery_task_id",
                ),
                "classes": ("collapse",),
            },
        ),
    )


admin.site.register(AppCategories)
