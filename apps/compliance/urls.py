from django.urls import path

from apps.compliance import views

urlpatterns = [
    path("status/", views.ComplianceStatusView.as_view(), name="compliance-status"),
    path("report/", views.ComplianceReportView.as_view(), name="compliance-report"),
    path("keys/", views.SigningKeysView.as_view(), name="compliance-keys"),
]
