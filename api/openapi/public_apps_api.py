from typing import Any

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from rest_framework import viewsets
from rest_framework.exceptions import NotFound
from rest_framework.request import Request

from apps.app_registry import APP_REGISTRY
from apps.models import Apps, BaseAppInstance
from studio.utils import get_logger

logger = get_logger(__name__)

# Fields queried on every public app model
BASE_FIELDS = [
    "id",
    "name",
    "app_id",
    "url",
    "description",
    "created_on",
    "updated_on",
    "access",
    "latest_user_action",
    "k8s_user_app_status__status",
    "app_doi",
]

# Nested output objects: object name -> {output key: ORM lookup, or (ORM lookup, transform function)}
# These fields exist only on some app models (e.g. DashInstance, ShinyInstance), not on BaseAppInstance.
# Each lookup is queried only if the model has the field its lookup starts from; otherwise its value is None
# (before any transform is applied).
FieldSpec = str | tuple[str, Any]

NESTED_FIELDS: dict[str, dict[str, FieldSpec]] = {
    # How the app is deployed: resource limits, container image and port, upload size and volume
    "deployment": {
        # Resource limits taken from the app's Flavor
        "cpu_lim": "flavor__cpu_lim",
        "ram_lim": "flavor__mem_lim",
        "gpu_lim": "flavor__gpu_lim",
        "ephmem_lim": "flavor__ephmem_lim",
        # Helm chart used to deploy the app, from BaseAppInstance
        "chart": "chart",
        # Container image and port, from the app-type model
        "image": "image",
        "port": "port",
        # Container user id and volume mount path, from the app-type model
        "user_id": "user_id",
        "mounted_volume_path": "path",
        # Stored as a number of megabytes; returned with its unit, e.g. "100M"
        "upload_size": ("upload_size", lambda value: f"{value}M" if value is not None else None),
        # True if the app has a Volume attached, False otherwise (including app types without a volume field)
        "mounted_volume": ("volume", lambda value: value is not None),
    },
}


def _lookup_and_transform(spec: FieldSpec) -> tuple[str, Any]:
    """Split a NESTED_FIELDS entry into its ORM lookup and its transform function (None if there is none)."""
    if isinstance(spec, tuple):
        return spec
    return spec, None


def _public_apps_cache_timeout() -> int:
    return getattr(settings, "PUBLIC_APPS_CACHE_TIMEOUT", 30)


def _has_field(model_class, field_name: str) -> bool:
    return any(f.name == field_name for f in model_class._meta.get_fields())


def _values_fields(model_class) -> list[str]:
    """The fields to query for this app model: the base fields plus the nested-object fields the model has."""
    fields = list(BASE_FIELDS)
    for group in NESTED_FIELDS.values():
        for spec in group.values():
            lookup, _ = _lookup_and_transform(spec)
            if _has_field(model_class, lookup.split("__")[0]):
                fields.append(lookup)
    return fields


def _format_app(item: dict[str, Any]) -> str:
    """
    Turn a queried row into the output shape, in place. Returns the computed app status.
    """
    # These are only needed to compute app_status; they are not part of the output
    latest_user_action = item.pop("latest_user_action", None)
    k8s_status = item.pop("k8s_user_app_status__status", None)

    # Expose app_doi as doi in the output
    item["doi"] = item.pop("app_doi", None)

    # Group fields into nested objects (e.g. "deployment"). A value is None if the app's
    # model doesn't have that field, or the field is empty (e.g. the app has no flavor).
    for group_name, group in NESTED_FIELDS.items():
        nested = {}
        for output_key, spec in group.items():
            lookup, transform = _lookup_and_transform(spec)
            value = item.pop(lookup, None)
            nested[output_key] = transform(value) if transform else value
        item[group_name] = nested

    app_status = BaseAppInstance.convert_to_app_status(latest_user_action, k8s_status)
    item["app_status"] = app_status
    return app_status


def _add_app_type_data(apps: list[dict[str, Any]]) -> list[dict[str, Any]]:
    app_ids = {app["app_id"] for app in apps}
    app_types = Apps.objects.in_bulk(app_ids)

    for app in apps:
        assert app["app_status"] != "Deleted"
        app_type = app_types.get(app["app_id"])
        app["app_type"] = app_type.name if app_type else ""

        # Remove misleading app_id from the final output because it only refers to the app type
        del app["app_id"]

    return apps


def _get_public_apps(limit: int | None) -> list[dict[str, Any]]:
    list_apps_dict = {}

    for model_class in APP_REGISTRY.iter_orm_models():
        # Loop over all models, and check if they have the access and description field
        # Note: It is not possible to use BaseAppInstance.objects.get_app_instances_not_deleted here
        # This is the reason for looping over model_class instead
        if hasattr(model_class, "description") and hasattr(model_class, "access"):
            queryset = model_class.objects.filter(access="public").values(*_values_fields(model_class))

            # Using a dictionary to avoid duplicates for shiny apps
            for item in queryset:
                app_status = _format_app(item)

                # Do not include deleted apps
                if app_status != "Deleted":
                    list_apps_dict[item["id"]] = item

    list_apps = sorted(list_apps_dict.values(), key=lambda x: x["created_on"], reverse=True)
    if limit is not None and limit > 0:
        list_apps = list_apps[:limit]

    return _add_app_type_data(list_apps)


class PublicAppsAPI(viewsets.ReadOnlyModelViewSet):
    """
    The Public Apps API with read-only methods to get public apps information.
    """

    def list_apps(self, request: Request) -> Any:
        """
        This endpoint gets a list of public apps.
        :returns list: A list of app information, ordered by date created from the most recent to the oldest.

        Available GET query parameters:
        - limit: integer. Optional. Determines the maximum number of records to return.

        Example requests:
        /openapi/v1/public-apps
        /openapi/v1/public-apps?limit=5
        """
        logger.info("PublicAppsAPI. Entered list method. Requested API version %s", request.version)

        # Handle user input parameters
        limit: int | None = request.GET.get("limit")

        try:
            limit = int(limit) if limit else None
        except Exception:
            return JsonResponse({"error": "The input limit in invalid."}, status=403)

        # NB: It is important that it only returns public apps
        try:
            cache_key = f"openapi_public_apps:v1:{limit}"
            list_apps = cache.get(cache_key)
            if list_apps is None:
                list_apps = _get_public_apps(limit)
                cache.set(cache_key, list_apps, timeout=_public_apps_cache_timeout())

        except Exception as e:
            logger.error("Unable to collect a list of the public apps. %s", e)
            return JsonResponse({"error": f"Unable to collect a list of the public apps. {e}"}, status=500)

        data = {"data": list_apps}
        return JsonResponse(data)

    def retrieve(self, request: Request, pk_in: int) -> Any:
        """
        This endpoint retrieves a single public app instance.
        :pk_in: The primary key of the public app to return.
        :returns dict: A dict of app information.
        """
        logger.info("PublicAppsAPI. Entered retrieve method. Requested API version %s", request.version)

        # Handle user input parameters
        if pk_in is None or pk_in < 1:
            return JsonResponse({"error": "The input app id in invalid."}, status=403)

        # First retrieve the app slug by id
        app = BaseAppInstance.objects.select_related("app").filter(pk=pk_in).first()

        if app is None:
            raise NotFound("An app with this id does not exist.")

        app_slug = app.app.slug
        model_class = APP_REGISTRY.get_orm_model(app_slug)

        if not hasattr(model_class, "description") or not hasattr(model_class, "access"):
            raise NotFound("An app with this id does not exist (incorrect type).")

        try:
            queryset = model_class.objects.filter(pk=pk_in).filter(access="public").values(*_values_fields(model_class))

        except Exception as e:
            logger.error("Unable to get public app. %s", e)
            return JsonResponse({"error": f"Unable to get public app. {e}"}, status=500)

        app_instance = get_object_or_404(queryset, pk=pk_in)
        if app_instance is None:
            raise NotFound("A public app with the requested id does not exist.")

        app_status = _format_app(app_instance)

        if app_status == "Deleted":
            raise NotFound("This app has been deleted")

        if app_instance.get("access", False) != "public":
            raise NotFound("This app is non-existent or not public")

        app_instance["app_type"] = app.app.name

        # Remove misleading app_id from the final output because it only refers to the app type
        del app_instance["app_id"]

        data = {"app": app_instance}
        return JsonResponse(data)
