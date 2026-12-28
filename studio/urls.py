"""studio URL Configuration

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/3.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""

import os

from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.staticfiles.urls import staticfiles_urlpatterns
from django.urls import include, path, re_path
from django_altcha import AltchaChallengeView

from apps.views import record_lookup
from studio.metrics import metrics_view

from . import views

# DB-free error handlers, to avoid leaking pooled connections on the ASGI error
handler403 = "studio.error_views.handler403"
handler404 = "studio.error_views.handler404"
handler500 = "studio.error_views.handler500"

urlpatterns = (
    [
        path(settings.DJANGO_ADMIN_URL_PATH.rstrip("/") + "/", admin.site.urls, name="django-admin"),
        path("accounts/password_reset/", views.PassResetView.as_view(), name="password_reset"),
        path("accounts/", include("django.contrib.auth.urls")),
        path("accounts/", include("django.contrib.auth.urls")),
        path("user/profile/", views.profile, name="user-profile"),
        path("user/delete-account/", views.delete_account, name="delete_account"),
        path(
            "user/delete-account-action/<int:user_id>",
            views.delete_account_post_handler,
            name="delete_account_post_handler",
        ),
        path("status", views.status_view, name="status"),
        path("status/invenio", views.status_invenio_view, name="status_invenio"),
        path("status/harbor", views.status_harbor_view, name="status_harbor"),
        path("status/liveness", views.liveness_view, name="liveness"),
        re_path(r"^metrics/?$", metrics_view, name="metrics"),
        path("user/account-deleted/<int:user_id>", views.account_deleted, name="account_deleted"),
        path("auth/", views.AuthView.as_view()),
        # API paths using NamespaceVersioning
        path("openapi/beta/", include("api.openapi.urls", namespace="beta")),
        path("openapi/v1/", include("api.openapi.urls", namespace="v1")),
        path("openapi/", include("api.openapi.urls")),
        path("api/", include("api.urls", namespace="api")),
        path("api/v1/", include("api.urls", namespace="api-v1")),
        # for django-wiki
        path("docs/notifications/", include("django_nyt.urls")),
        path("docs/", include("wiki.urls")),
        path("projects/", include("projects.urls", namespace="projects")),
        path("", include("common.urls", namespace="common")),
        path("", include("models.urls", namespace="models")),
        path("", include("portal.urls", namespace="portal")),
        path("projects/<project>/apps/", include("apps.urls", namespace="apps")),
        path("doi_minting/", include("doi_minting.urls")),
        path("altcha/challenge/", AltchaChallengeView.as_view(), name="altcha_challenge"),
        path("records/<record_id>/", record_lookup, name="app-details"),
    ]
    + staticfiles_urlpatterns()
    + static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
)

if os.getenv("PROFILING_ENABLED", "false").lower() == "true":
    urlpatterns += [
        path("silk/", include("silk.urls", namespace="silk")),
        path("__debug__/", include("debug_toolbar.urls")),
    ]
