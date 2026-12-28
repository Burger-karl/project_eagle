"""Project Eagle URL Configuration."""
from django.contrib import admin
from django.http import HttpResponse
from django.urls import path, include
from django.views.generic import RedirectView
from drf_spectacular.views import (
    SpectacularAPIView,
    SpectacularSwaggerView,
    SpectacularRedocView,
)

urlpatterns = [
    path("", RedirectView.as_view(url="/dashboard/", permanent=False)),
    # Liveness probe for the hosting platform: no login, no database
    path("healthz/", lambda request: HttpResponse("ok", content_type="text/plain"), name="healthz"),
    path("admin/",    admin.site.urls),

    # ── API Endpoints ─────────────────────────────────────────
    path("api/invoices/",  include("apps.invoices.urls")),
    path("api/reporting/", include("apps.reporting.urls")),
    path("api/compliance/", include("apps.compliance.urls")),
    path("api/excel/",    include("apps.excel_intake.urls")),
    path("dashboard/", include("apps.dashboard.urls")),

    # ── API Documentation ─────────────────────────────────────
    path("api/schema/",   SpectacularAPIView.as_view(),   name="schema"),
    path("api/docs/",     SpectacularSwaggerView.as_view(url_name="schema"), name="swagger-ui"),
    path("api/redoc/",    SpectacularRedocView.as_view(url_name="schema"),   name="redoc"),
]
