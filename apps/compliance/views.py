"""System Integrator compliance API: status, audit report, public signing keys."""

from datetime import datetime

from django.conf import settings
from django.http import HttpResponse
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.compliance import audit, reports, watchdog
from apps.compliance.models import KeyStatus, SigningKey


def _date(value, name):
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%d").date()
    except ValueError:
        raise ValueError(f"{name} must be YYYY-MM-DD")


class ComplianceStatusView(APIView):
    """GET /api/compliance/status/ — SI identity, signing key, audit chains, open findings."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        key = SigningKey.objects.filter(status=KeyStatus.ACTIVE).order_by("-activated_at").first()
        return Response({
            "system_integrator": settings.SI_NAME,
            "si_licence_number": settings.SI_LICENCE_NUMBER,
            "signing_key": {"kid": key.kid, "algorithm": key.algorithm,
                            "activated_at": key.activated_at} if key else None,
            "audit_chains": audit.verify_all(limit=200),
            "findings": watchdog.findings(include_app_health=False),
        })


class ComplianceReportView(APIView):
    """GET /api/compliance/report/?from=YYYY-MM-DD&to=YYYY-MM-DD&client=<id>&format=csv|json"""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        try:
            start = _date(request.query_params.get("from"), "from")
            end = _date(request.query_params.get("to"), "to")
        except ValueError as exc:
            return Response({"error": str(exc)}, status=400)
        data = reports.rows(start, end, request.query_params.get("client") or None)
        head = reports.header()
        if request.query_params.get("format", "csv").lower() == "json":
            return Response({**head, "rows": data})
        response = HttpResponse(reports.to_csv(data, head), content_type="text/csv")
        name = f"eagle-compliance-{start or 'all'}-{end or 'now'}.csv"
        response["Content-Disposition"] = f'attachment; filename="{name}"'
        return response


class SigningKeysView(APIView):
    """GET /api/compliance/keys/ — public keys, so an auditor can verify signatures."""
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response([{
            "kid": k.kid, "algorithm": k.algorithm, "status": k.status,
            "activated_at": k.activated_at, "retired_at": k.retired_at,
            "revoked_at": k.revoked_at, "revocation_reason": k.revocation_reason,
            "public_key_pem": k.public_key_pem,
        } for k in SigningKey.objects.all()])
