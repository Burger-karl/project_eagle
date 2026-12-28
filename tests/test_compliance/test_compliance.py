"""
System Integrator duties: credential encryption, signing keys, pre-submission
checks, the signed audit chain, monitoring and reports.
"""

import copy
import secrets
from datetime import timedelta
from decimal import Decimal
from unittest.mock import MagicMock, patch

import pytest
from cryptography.fernet import Fernet
from django.db import connection
from django.test import override_settings
from django.utils import timezone

from apps.firs.amounts import finalise_amounts
from apps.firs.providers.base import ProviderStatus, SubmissionResult

pytestmark = pytest.mark.django_db

# Generated per run so no credential-looking literal sits in the source.
FAKE_API_KEY = "NGA_TEST_" + secrets.token_hex(8)


def make_company(**extra):
    from apps.core.models import ClientCompany
    defaults = dict(name="Acme Ltd", tin="12345678-0001", address="1 Marina, Lagos", email="a@acme.ng",
                    mssql_server="S", mssql_database="D", firs_api_key=FAKE_API_KEY)
    defaults.update(extra)
    return ClientCompany.objects.create(**defaults)


def make_mapped(**extra):
    mapped = {
        "invoice_number": "INV-001", "invoice_date": "2026-11-20", "due_date": "2026-12-20",
        "document_type": "380", "invoice_type": "B2B", "currency_code": "NGN",
        "supplier_tin": "12345678-0001", "supplier_name": "Acme Ltd", "supplier_address": "1 Marina, Lagos",
        "buyer_tin": "87654321-0001", "buyer_name": "Buyer Ltd", "buyer_address": "2 Broad St, Lagos",
        "lines": [
            {"line_number": "1", "description": "Consulting", "quantity": 2, "unit_price": 1000,
             "line_net_amount": 2000, "vat_rate": 7.5, "tax_category": "S"},
            {"line_number": "2", "description": "Exports", "quantity": 1, "unit_price": 500,
             "line_net_amount": 500, "vat_rate": 0, "tax_category": "Z"},
        ],
    }
    finalise_amounts(mapped)
    mapped.update(extra)
    return mapped


class FakeProvider:
    name = "digitax"

    def __init__(self, result=None):
        self.calls = []
        self.result = result

    def validate_tin(self, tin):
        return {"success": True, "supported": False}

    def submit(self, mapped):
        self.calls.append(mapped)
        if self.result is not None:
            return copy.copy(self.result)
        return SubmissionResult(success=True, provider=self.name, payload={"trader_invoice_number": mapped["invoice_number"],
                                                                         "amount": 2650.0},
                                irn=f"{mapped['invoice_number'].replace('-', '')}-E3A89069-20261208",
                                qr_code="qr-data", provider_invoice_id="p1", provider_status=ProviderStatus.SIGNED,
                                raw={"status": "COMPLETED"}, status_code=201)


def raw_column(model, pk, column):
    with connection.cursor() as c:
        c.execute(f"SELECT {column} FROM {model._meta.db_table} WHERE id = %s",
                  [model._meta.pk.get_db_prep_value(pk, connection)])
        return c.fetchone()[0]


# ── Credentials encrypted at rest ─────────────────────────────

class TestEncryptedCredentials:

    def test_stored_encrypted_read_plain(self):
        from apps.core.models import ClientCompany
        company = make_company(mssql_password=secrets.token_urlsafe(12))
        stored = raw_column(ClientCompany, company.pk, "firs_api_key")
        assert stored.startswith("enc1:") and "NGA_TEST" not in stored
        assert raw_column(ClientCompany, company.pk, "mssql_password").startswith("enc1:")
        assert ClientCompany.objects.get(pk=company.pk).firs_api_key == FAKE_API_KEY

    def test_legacy_plaintext_is_read_then_encrypted_on_save(self):
        from apps.core.models import ClientCompany
        company = make_company()
        with connection.cursor() as c:
            c.execute(f"UPDATE {ClientCompany._meta.db_table} SET firs_api_key = %s", ["old-plain-key"])
        company = ClientCompany.objects.get(pk=company.pk)
        assert company.firs_api_key == "old-plain-key"
        company.save()
        assert raw_column(ClientCompany, company.pk, "firs_api_key").startswith("enc1:")

    def test_key_rotation(self):
        from django.core.management import call_command
        from apps.core.models import ClientCompany
        old, new = Fernet.generate_key().decode(), Fernet.generate_key().decode()
        with override_settings(FIELD_ENCRYPTION_KEYS=old):
            company = make_company()
        with override_settings(FIELD_ENCRYPTION_KEYS=f"{new},{old}"):
            assert ClientCompany.objects.get(pk=company.pk).firs_api_key == FAKE_API_KEY
            call_command("encrypt_credentials", stdout=MagicMock())
        with override_settings(FIELD_ENCRYPTION_KEYS=new):
            assert ClientCompany.objects.get(pk=company.pk).firs_api_key == FAKE_API_KEY


# ── Signing keys ──────────────────────────────────────────────

class TestSigningKeys:

    def test_sign_and_verify(self):
        from apps.compliance import signing
        kid, sig = signing.sign(b"hello")
        assert signing.verify(b"hello", sig, kid) == ""
        assert signing.verify(b"hellO", sig, kid) == "signature does not match"

    def test_rotation_keeps_one_active(self):
        from apps.compliance import signing
        from apps.compliance.models import KeyStatus, SigningKey
        first = signing.active_key()
        second = signing.rotate()
        assert first.kid != second.kid
        assert SigningKey.objects.filter(status=KeyStatus.ACTIVE).count() == 1
        assert SigningKey.objects.get(kid=first.kid).status == KeyStatus.RETIRED

    def test_private_key_encrypted_at_rest(self):
        from apps.compliance import signing
        from apps.compliance.models import SigningKey
        key = signing.active_key()
        assert raw_column(SigningKey, key.pk, "private_key_pem").startswith("enc1:")

    def test_signature_after_revocation_is_invalid(self):
        from apps.compliance import signing
        key = signing.active_key()
        kid, sig = signing.sign(b"data", key)
        signing.revoke(kid, "laptop stolen")
        assert signing.verify(b"data", sig, kid, signed_at=timezone.now() - timedelta(days=1)) == ""
        assert "revoked" in signing.verify(b"data", sig, kid, signed_at=timezone.now())


# ── Pre-submission checks ─────────────────────────────────────

class TestChecks:

    def test_clean_invoice_passes(self):
        from apps.compliance.checks import check_invoice
        problems, warnings = check_invoice(make_mapped())
        assert problems == [] and warnings == []

    @pytest.mark.parametrize("change,expected", [
        ({"supplier_address": ""}, "supplier address is missing"),
        ({"buyer_tin": ""}, "B2B invoice has no customer TIN"),
        ({"invoice_number": ""}, "invoice number is missing"),
        ({"invoice_date": "20/11/2026"}, "not a date"),
        ({"document_type": "999"}, "document type"),
        ({"vat_amount": Decimal("1.00")}, "VAT is 1.00"),
        ({"gross_amount": Decimal("9.99")}, "gross 9.99"),
        ({"currency_code": "USD"}, "NGN"),
        ({"lines": []}, "no lines"),
    ])
    def test_problems(self, change, expected):
        from apps.compliance.checks import check_invoice
        problems, _ = check_invoice(make_mapped(**change))
        assert any(expected in p for p in problems), problems

    def test_vat_rate_must_fit_category(self):
        from apps.compliance.checks import check_invoice
        mapped = make_mapped()
        mapped["lines"][0]["vat_rate"] = 5.0
        problems, _ = check_invoice(mapped)
        assert any("VAT rate 5.0%" in p for p in problems)

    def test_credit_note_without_irn_warns(self):
        from apps.compliance.checks import check_invoice
        problems, warnings = check_invoice(make_mapped(document_type="381"))
        assert problems == [] and any("original invoice's IRN" in w for w in warnings)


# ── Gateway + audit chain ─────────────────────────────────────

class TestGateway:

    def test_blocked_invoice_is_not_sent_but_recorded(self):
        from apps.compliance.gateway import transmit
        from apps.compliance.models import TransmissionRecord
        company, provider = make_company(), FakeProvider()
        result = transmit(provider, make_mapped(supplier_address=""), client=company, source="EXCEL", source_ref="r1")
        assert not result.success and result.error_code == "COMPLIANCE_CHECK"
        assert provider.calls == []
        rec = TransmissionRecord.objects.get()
        assert rec.blocked and rec.problems == ["supplier address is missing"] and rec.seq == 1

    def test_accepted_invoice_is_signed_and_chained(self):
        from apps.compliance import audit
        from apps.compliance.gateway import transmit
        from apps.compliance.models import TransmissionRecord
        company, provider = make_company(), FakeProvider()
        r1 = transmit(provider, make_mapped(), client=company, source="SAGE200", source_ref="a")
        r2 = transmit(provider, make_mapped(invoice_number="INV-002"), client=company, source="SAGE200", source_ref="b")
        assert r1.success and r1.audit_id and r2.audit_id
        first, second = TransmissionRecord.objects.order_by("seq")
        assert (first.seq, second.seq) == (1, 2)
        assert second.prev_hash == first.entry_hash
        assert first.irn and first.payload["amount"] == 2650.0
        assert audit.verify_chain(str(company.pk))["ok"]

    def test_missing_stamp_warns(self):
        from apps.compliance.gateway import transmit
        result = transmit(FakeProvider(SubmissionResult(success=True, provider="digitax", irn="INV001-E3A89069-20261208")),
                          make_mapped(), client=make_company(), source="EXCEL")
        assert any("QR code / CSID" in w for w in result.warnings)

    def test_audit_failure_does_not_lose_result(self):
        from apps.compliance.gateway import transmit
        with patch("apps.compliance.audit.record", side_effect=RuntimeError("db down")):
            result = transmit(FakeProvider(), make_mapped(), client=make_company(), source="EXCEL")
        assert result.success and "audit record could not be written" in result.warnings


class TestTamperDetection:

    def _chain(self, n=3):
        from apps.compliance.gateway import transmit
        company = make_company()
        for i in range(n):
            transmit(FakeProvider(), make_mapped(invoice_number=f"INV-{i}"), client=company, source="EXCEL")
        return str(company.pk)

    def test_changed_field(self):
        from apps.compliance import audit
        from apps.compliance.models import TransmissionRecord
        chain = self._chain()
        TransmissionRecord.objects.filter(seq=2).update(irn="FORGED-E3A89069-20261208")
        result = audit.verify_chain(chain)
        assert not result["ok"] and any("#2" in e and "changed" in e for e in result["errors"])

    def test_changed_payload(self):
        from apps.compliance import audit
        from apps.compliance.models import TransmissionRecord
        chain = self._chain()
        TransmissionRecord.objects.filter(seq=1).update(payload={"amount": "1.00"})
        assert any("payload_sha256" in e for e in audit.verify_chain(chain)["errors"])

    def test_deleted_record(self):
        from apps.compliance import audit
        from apps.compliance.models import TransmissionRecord
        chain = self._chain()
        TransmissionRecord.objects.filter(seq=2).delete()
        errors = audit.verify_chain(chain)["errors"]
        assert any("missing" in e for e in errors) and any("does not link" in e for e in errors)

    def test_verify_command_exit_code(self):
        from django.core.management import call_command
        from apps.compliance.models import TransmissionRecord
        self._chain(2)
        call_command("verify_audit", stdout=MagicMock())
        TransmissionRecord.objects.filter(seq=1).update(error="edited")
        with pytest.raises(SystemExit):
            call_command("verify_audit", stdout=MagicMock())


# ── Pipelines go through the gateway ──────────────────────────

class TestPipelines:

    def test_sage200_submission_is_audited_and_not_falsely_written_back(self):
        from apps.compliance.models import TransmissionRecord
        from apps.invoices.models import Invoice, InvoiceStatus
        from apps.invoices.pipeline import InvoicePipeline
        from tests.test_invoices.test_pipeline import SAMPLE_RAW_INVOICE
        company = make_company()
        pipeline = InvoicePipeline(company)
        pipeline._provider = FakeProvider()
        assert pipeline._process_single(dict(SAMPLE_RAW_INVOICE)) == "cleared"
        invoice = Invoice.objects.get()
        # no Sage API credentials: nothing was written back, so it stays CLEARED
        assert invoice.status == InvoiceStatus.CLEARED and invoice.written_back_at is None
        rec = TransmissionRecord.objects.get()
        assert rec.source == "SAGE200" and rec.source_ref == str(invoice.id) and rec.success

    def test_invalid_buyer_tin_becomes_b2c(self):
        from apps.invoices.pipeline import InvoicePipeline
        from tests.test_invoices.test_pipeline import SAMPLE_RAW_INVOICE
        company = make_company()
        provider = FakeProvider()
        provider.validate_tin = lambda tin: {"success": False}
        pipeline = InvoicePipeline(company)
        pipeline._provider = provider
        with patch("apps.sage200.field_mapper.Sage200FieldMapper._buyer_tin", return_value="bad-tin"):
            pipeline._process_single(dict(SAMPLE_RAW_INVOICE))
        assert provider.calls[0]["invoice_type"] == "B2C" and provider.calls[0]["buyer_tin"] == ""


# ── Monitoring and reports ────────────────────────────────────

class TestWatchdog:

    def test_stuck_and_tampered(self):
        from apps.compliance import watchdog
        from apps.compliance.gateway import transmit
        from apps.compliance.models import TransmissionRecord
        from apps.invoices.models import Invoice, InvoiceStatus
        company = make_company()
        transmit(FakeProvider(), make_mapped(), client=company, source="EXCEL")
        TransmissionRecord.objects.update(irn="X")
        Invoice.objects.create(client=company, sage_invoice_id="1", sage_invoice_number="S1", sage_account_ref="A",
                               invoice_date="2026-11-01", supplier_tin="t", supplier_name="n", supplier_address="a",
                               buyer_name="b", buyer_address="a", net_amount=1, vat_amount=0, gross_amount=1,
                               status=InvoiceStatus.SUBMITTING,
                               last_attempt_at=timezone.now() - timedelta(hours=2))
        codes = {f["code"] for f in watchdog.findings()}
        assert {"STUCK_SUBMITTING", "AUDIT_TAMPERED"} <= codes

    @override_settings(ALERT_EMAIL="ops@example.com", EMAIL_BACKEND="django.core.mail.backends.locmem.EmailBackend")
    def test_alert_is_not_repeated(self):
        from django.core import mail
        from django.core.cache import cache
        from apps.compliance import watchdog
        cache.clear()
        items = [{"severity": "error", "code": "X", "count": 1, "message": "m"}]
        assert watchdog.alert(items) is True
        assert watchdog.alert(items) is False
        assert len(mail.outbox) == 1


class TestApi:

    def _client(self):
        from django.contrib.auth.models import User
        from rest_framework.test import APIClient
        client = APIClient()
        client.force_authenticate(User.objects.create_user("u"))
        return client

    def test_requires_login(self):
        from rest_framework.test import APIClient
        assert APIClient().get("/api/compliance/status/").status_code in (401, 403)

    @override_settings(SI_LICENCE_NUMBER="NITDA/SI/0001")
    def test_report_csv(self):
        from apps.compliance.gateway import transmit
        company = make_company()
        transmit(FakeProvider(), make_mapped(), client=company, source="EXCEL", source_ref="r1")
        transmit(FakeProvider(), make_mapped(buyer_name=""), client=company, source="EXCEL", source_ref="r2")
        resp = self._client().get("/api/compliance/report/")
        body = resp.content.decode()
        assert resp.status_code == 200 and "NITDA/SI/0001" in body
        assert ",accepted," in body and ",blocked," in body
        assert body.count(",ok") == 2 and "INTEGRITY CHECK FAILED" not in body

    def test_status(self):
        resp = self._client().get("/api/compliance/status/")
        assert resp.status_code == 200 and "findings" in resp.json()


class TestAdminSecrets:

    def test_blank_secret_keeps_stored_value_and_is_never_rendered(self):
        from django.forms.models import model_to_dict
        from apps.core.admin import ClientCompanyForm
        db_password = secrets.token_urlsafe(12)
        company = make_company(mssql_password=db_password)
        data = {k: v for k, v in model_to_dict(company).items() if v is not None}
        data.update(firs_api_key="", mssql_password="")
        form = ClientCompanyForm(data=data, instance=company)
        assert form.is_valid(), form.errors
        assert "NGA_TEST" not in str(form["firs_api_key"])
        saved = form.save()
        assert saved.firs_api_key == FAKE_API_KEY and saved.mssql_password == db_password


@override_settings(SI_NAME="Eagle SI", SI_LICENCE_NUMBER="NITDA/SI/0042")
def test_dashboard_shows_si_licence():
    from django.contrib.auth.models import User
    from django.test import Client
    client = Client()
    client.force_login(User.objects.create_user("staff", is_staff=True))
    body = client.get("/dashboard/").content.decode()
    assert "NITDA/SI/0042" in body and "Eagle SI" in body


@override_settings(SANDBOX_ONLY=True)
def test_sandbox_only_blocks_a_live_app():
    from apps.compliance.gateway import transmit
    from apps.firs.providers.base import ProviderConfigError

    class LiveProvider(FakeProvider):
        def ensure_sandbox(self):
            raise ProviderConfigError("not a sandbox key")

    live, sandbox = LiveProvider(), FakeProvider()
    sandbox.ensure_sandbox = lambda: None
    company = make_company()
    blocked = transmit(live, make_mapped(), client=company, source="EXCEL")
    assert not blocked.success and blocked.error_code == "COMPLIANCE_CHECK" and "SANDBOX_ONLY" in blocked.error
    assert live.calls == []
    assert transmit(sandbox, make_mapped(), client=company, source="EXCEL").success


def test_healthz_and_root_redirect():
    from django.test import Client
    client = Client()
    assert client.get("/healthz/").content == b"ok"
    assert client.get("/").headers["Location"] == "/dashboard/"
