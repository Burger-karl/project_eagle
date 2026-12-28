"""Hosted demo (DEMO_MODE): health, the transmissions feed, ensure_client and watchdog scope."""
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import override_settings
from django.urls import reverse
from rest_framework.test import APIClient

from apps.compliance import audit, watchdog
from apps.core.models import ClientCompany
from apps.firs.providers.base import SubmissionResult
from apps.invoices.models import Invoice, InvoiceStatus

pytestmark = pytest.mark.django_db


@pytest.fixture
def api(django_user_model):
    client = APIClient()
    client.force_authenticate(django_user_model.objects.create_user("staff", is_staff=True))
    return client


def make_company(name="Acme Ltd", tin="12345678-0001", **extra):
    return ClientCompany.objects.create(name=name, tin=tin, address="Lagos", email="a@example.com",
                                        mssql_server=extra.pop("mssql_server", "srv"),
                                        mssql_database="db", **extra)


class _App:
    name = "digitax"

    def health_check(self):
        return {"success": True, "provider": self.name}


def test_demo_health_reports_sage_and_redis_as_not_used(api, monkeypatch):
    make_company()
    monkeypatch.setattr("apps.firs.providers.get_provider", lambda company: _App())
    with override_settings(DEMO_MODE=True):
        r = api.get(reverse("health"))
    assert r.status_code == 200
    assert r.data["sage200_odbc"] == "not_used" and r.data["redis"] == "not_used"


def test_excel_only_client_skips_the_sage_check(api, monkeypatch):
    make_company(mssql_server="")
    monkeypatch.setattr("apps.firs.providers.get_provider", lambda company: _App())
    monkeypatch.setattr("apps.invoices.views.Sage200ODBCClient",
                        lambda company: pytest.fail("ODBC must not be tried without a server"))
    assert api.get(reverse("health")).data["sage200_odbc"] == "not_used"


def _record(company, number, success, blocked=False):
    result = SubmissionResult(success=success, provider="digitax", payload={"n": number},
                              irn=f"{number}-ABC-20261228" if success else "",
                              error=None if success else "Buyer TIN not found")
    return audit.record(client=company, source="EXCEL", source_ref="1", mapped={"invoice_number": number},
                        provider="digitax", result=result, blocked=blocked,
                        problems=["supplier TIN missing"] if blocked else [], warnings=[])


def test_transmissions_feed_counts_and_lists_records(api):
    company = make_company()
    _record(company, "INV1", True)
    _record(company, "INV2", False)
    _record(company, "INV3", False, blocked=True)

    r = api.get(reverse("dashboard:transmissions"), {"limit": 2})
    assert r.status_code == 200
    assert r.data["totals"] == {"total": 3, "accepted": 1, "blocked": 1, "failed": 1}
    assert r.data["by_source"] == {"EXCEL": 3}
    assert [x["invoice_number"] for x in r.data["recent"]] == ["INV3", "INV2"]
    assert r.data["recent"][0]["source_label"] == "Excel" and "payload" not in r.data["recent"][0]


def test_dashboard_page_carries_demo_flags(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("staff", is_staff=True))
    with override_settings(DEMO_MODE=True, SANDBOX_ONLY=True):
        html = client.get(reverse("dashboard:index")).content.decode()
    assert 'data-demo="1"' in html and 'data-sandbox-only="1"' in html
    assert "/dashboard/api/transmissions/" in html and "/api/compliance/status/" in html


def test_ensure_client_creates_once(monkeypatch):
    monkeypatch.setenv("EAGLE_CLIENT_TIN", "31569955-0001")
    monkeypatch.setenv("EAGLE_CLIENT_NAME", "Demo Supplier")
    call_command("ensure_client")
    call_command("ensure_client")  # second start: left unchanged
    c = ClientCompany.objects.get()
    assert (c.name, c.tin, c.is_active, c.mssql_server) == ("Demo Supplier", "31569955-0001", True, "")


def test_ensure_client_needs_a_tin(monkeypatch):
    monkeypatch.delenv("EAGLE_CLIENT_TIN", raising=False)
    with pytest.raises(CommandError):
        call_command("ensure_client")


def test_watchdog_ignores_inactive_clients():
    sample = make_company(name="Sample", tin="00000000-0000", is_active=False)
    Invoice.objects.create(client=sample, sage_invoice_id="1", sage_invoice_number="S1", invoice_date="2026-12-01",
                           buyer_name="B", net_amount=100, vat_amount=7.5, gross_amount=107.5,
                           status=InvoiceStatus.FAILED, submission_attempts=5)
    codes = {f["code"] for f in watchdog.findings()}
    assert "RETRIES_EXHAUSTED" not in codes

    live = make_company()
    Invoice.objects.create(client=live, sage_invoice_id="2", sage_invoice_number="L1", invoice_date="2026-12-01",
                           buyer_name="B", net_amount=100, vat_amount=7.5, gross_amount=107.5,
                           status=InvoiceStatus.FAILED, submission_attempts=5)
    assert "RETRIES_EXHAUSTED" in {f["code"] for f in watchdog.findings()}
