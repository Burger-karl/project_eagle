"""
Interswitch (SwitchTax) adapter, against the request/response samples in Interswitch's
official NRS E-Invoicing documentation. HTTP is mocked with `responses`; the opt-in live
sandbox tests at the bottom need INTERSWITCH_SANDBOX_LIVE=1 and real .env values.
"""
import json
import os
import re
from datetime import date
from decimal import Decimal
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
import responses
from django.core.cache import cache
from django.core.management import CommandError, call_command

from apps.firs.amounts import finalise_amounts
from apps.firs.providers import ProviderConfigError, ProviderStatus, get_provider
from apps.firs.providers.interswitch import (
    InterswitchProvider, find_business_id, normalise_phone, payload_problems,
)

BASE = "https://isw-sandbox.test"
TOKEN = f"{BASE}/Api/SwitchTax/Token"
POST = f"{BASE}/Api/SwitchTax/postInvoice"
BUSINESS = "1c6eaf77-d0bd-455c-9c5c-500a3f1dbfb2"


@pytest.fixture(autouse=True)
def isw(settings):
    settings.INTERSWITCH_BASE_URL = BASE
    settings.INTERSWITCH_CLIENT_ID = "TEST001"
    settings.INTERSWITCH_CLIENT_SECRET = "RTR56457%4k"
    settings.INTERSWITCH_AGGREGATOR_ID = "B45BMQRSIE"
    settings.INTERSWITCH_ENVIRONMENT = "sandbox"
    settings.INTERSWITCH_BUSINESS_ID = BUSINESS
    settings.INTERSWITCH_SERVICE_ID = "6AFCD0BD"
    settings.INTERSWITCH_ISIC_CODE = "6201"
    settings.INTERSWITCH_SERVICE_CATEGORY = "Computer programming activities"
    settings.INTERSWITCH_HSN_CODE = ""
    settings.INTERSWITCH_SUPPLIER_PHONE = ""
    settings.INTERSWITCH_CUSTOMER_FALLBACK_EMAIL = "einvoice@example.com"
    settings.INTERSWITCH_CUSTOMER_FALLBACK_PHONE = "08031234567"
    settings.USE_FIRS_PRODUCTION = False
    cache.clear()
    return settings


def company(**kw):
    base = dict(app_provider="", firs_api_key="NGA_TEST_digitax", firs_secret_key="", email="ar@linkoptions.test",
                phone="0803 000 0000", nrs_business_id="", nrs_service_id="", tin="04702493-0001")
    base.update(kw)
    return SimpleNamespace(**base)


def provider(co=None):
    p = InterswitchProvider.from_settings(co or company())
    p.retry_backoff = (0, 0, 0)
    return p


def line(net, qty=1, rate=7.5, n=1, desc=None):
    return {"line_number": str(n), "description": desc or f"Support {n}", "quantity": qty, "unit_code": "EA",
            "unit_price": net / qty, "line_net_amount": net, "vat_rate": rate, "vat_amount": 0,
            "tax_category": "S" if rate else "Z"}


def mapped(lines=None, **over):
    m = {"invoice_number": "INV-0042", "invoice_date": "2026-09-14", "due_date": None, "document_type": "380",
         "invoice_type": "B2C", "supplier_tin": "04702493-0001", "supplier_name": "Link Options Systems Limited",
         "supplier_address": "Onikan,\nLagos", "buyer_tin": "", "buyer_name": "Walk-in", "buyer_address": "1 Marina",
         "lines": lines or [line(100000.0, qty=100), line(8000000.0, qty=4000, rate=0, n=2)]}
    finalise_amounts(m)
    m.update(over)
    return m


def token_ok():
    responses.post(TOKEN, json={"Token": "eyJ.test", "token_type": "bearer", "expires_in": 3600})


def accepted(irn="INV0042-6AFCD0BD-20261110"):
    return {"code": 201, "message": "Transmitted successfully",
            "data": {"IRN": irn, "PostingDateTime": "2026-11-10 10:00:00", "QRCodeData": "QkFTRTY0"}}


# ── Credentials and token ─────────────────────────────────────

class TestSetup:

    def test_registered(self, settings):
        settings.APP_PROVIDER = "digitax"
        assert isinstance(get_provider(company(), name="interswitch"), InterswitchProvider)

    def test_digitax_key_on_the_client_is_never_used_as_client_id(self, settings):
        settings.INTERSWITCH_CLIENT_ID = settings.INTERSWITCH_CLIENT_SECRET = ""
        with pytest.raises(ProviderConfigError, match="ClientId"):
            InterswitchProvider.from_settings(company(app_provider="digitax"))

    def test_client_fields_used_when_client_is_on_interswitch_and_env_is_blank(self, settings):
        settings.INTERSWITCH_CLIENT_ID = settings.INTERSWITCH_CLIENT_SECRET = ""
        p = InterswitchProvider.from_settings(company(app_provider="interswitch", firs_api_key="C1", firs_secret_key="S1"))
        assert p.credentials == {"client_id": "C1", "client_secret": "S1"}

    def test_base_url_required(self, settings):
        settings.INTERSWITCH_BASE_URL = ""
        with pytest.raises(ProviderConfigError, match="base URL"):
            provider()

    @responses.activate
    def test_token_is_json_client_credentials_and_cached(self):
        token_ok()
        p = provider()
        assert p.auth_headers() == {"Authorization": "Bearer eyJ.test"}
        p.auth_headers()
        assert len(responses.calls) == 1
        assert json.loads(responses.calls[0].request.body) == {"ClientId": "TEST001", "ClientSecret": "RTR56457%4k"}

    @responses.activate
    def test_bad_credentials_are_a_clear_failure(self):
        responses.post(TOKEN, status=401, json={"error": "invalid_client", "error_description": "bad secret"})
        r = provider().submit(mapped())
        assert not r.success and "token" in r.error.lower()


# ── Payload (official schema) ─────────────────────────────────

class TestPayload:

    def test_irn_is_invoice_service_id_date(self):
        assert provider().build_irn("INV-0042/A", date(2026, 11, 10)) == "INV0042A-6AFCD0BD-20261110"

    def test_irn_needs_service_id(self, settings):
        settings.INTERSWITCH_SERVICE_ID = ""
        with pytest.raises(ProviderConfigError, match="Service ID"):
            provider().build_payload(mapped())

    def test_client_service_id_overrides_env(self):
        p = provider(company(nrs_service_id="E3A89069"))
        assert "-E3A89069-" in p.build_payload(mapped())["irn"]

    def test_shape_matches_the_documented_sample(self):
        payload = provider().build_payload(mapped())
        assert payload_problems(payload) == []
        assert payload["business_id"] == BUSINESS and payload["invoice_type_code"] == "381"
        assert re.fullmatch(r"\d{2}:\d{2}:\d{2}", payload["issue_time"])
        sup = payload["accounting_supplier_party"]
        assert sup["telephone"] == "+2348030000000" and sup["postal_address"]["street_name"] == "Onikan, Lagos"
        assert sup["postal_address"]["country"] == "NG"
        assert "accounting_customer_party" not in payload            # B2C: no customer party
        first = payload["invoice_line"][0]
        assert first["isic_code"] == "6201" and first["item"]["sellers_item_identification"] == "6201"
        assert (first["invoiced_quantity"], first["price"]["price_amount"], first["line_extension_amount"]) == \
               (100.0, 1000.0, 100000.0)

    def test_amounts_match_the_documented_sample(self):
        # Interswitch's sample: 100 x 1,000 at 7.5% and 4,000 x 2,000 zero-rated -> payable 8,107,500.00
        payload = provider().build_payload(mapped())
        subs = payload["tax_total"][0]["tax_subtotal"]
        assert [(s["tax_category"]["id"], s["taxable_amount"], s["tax_amount"]) for s in subs] == \
               [("STANDARD_VAT", 100000.0, 7500.0), ("ZERO_VAT", 8000000.0, 0.0)]
        assert payload["legal_monetary_total"] == {"line_extension_amount": 8100000.0, "tax_exclusive_amount": 8100000.0,
                                                   "tax_inclusive_amount": 8107500.0, "payable_amount": 8107500.0}

    def test_b2b_has_customer_party_with_fallbacks(self):
        payload = provider().build_payload(mapped(invoice_type="B2B", buyer_tin="31569955-0001",
                                                  buyer_name="Financial Reporting Council"))
        cust = payload["accounting_customer_party"]
        assert cust["tin"] == "31569955-0001" and cust["email"] == "einvoice@example.com"
        assert cust["telephone"] == "+2348031234567"

    def test_hsn_used_for_goods(self, settings):
        settings.INTERSWITCH_ISIC_CODE = ""
        settings.INTERSWITCH_HSN_CODE, settings.INTERSWITCH_PRODUCT_CATEGORY = "8471.30", "Laptops"
        first = provider().build_payload(mapped())["invoice_line"][0]
        assert first["hsn_code"] == "8471.30" and "isic_code" not in first

    def test_credit_note_without_original_irn_is_flagged(self):
        problems = payload_problems(provider().build_payload(mapped(document_type="381")))
        assert any("billing_reference" in p for p in problems)

    def test_inexact_price_is_sent_as_one_unit(self):
        first = provider().build_payload(mapped(lines=[line(1000.0, qty=3)]))["invoice_line"][0]
        assert (first["invoiced_quantity"], first["price"]["price_amount"]) == (1.0, 1000.0)


# ── Submit ────────────────────────────────────────────────────

class TestSubmit:

    @responses.activate
    def test_accepted_invoice_is_final(self):
        token_ok()
        responses.post(POST, status=201, json=accepted())
        r = provider().submit(mapped())
        assert r.success and r.irn == "INV0042-6AFCD0BD-20261110" and r.qr_code == "QkFTRTY0"
        assert r.provider_status == ProviderStatus.TRANSMITTED       # terminal: never polled
        assert responses.calls[1].request.headers["Authorization"] == "Bearer eyJ.test"

    @responses.activate
    def test_duplicate_irn_is_explained(self):
        token_ok()
        responses.post(POST, status=400, json={"code": 400, "data": None, "message": "error has occurred", "error": {
            "handler": "invoice_actions", "details": "unable to complete this operation at this time",
            "public_message": "validation failed: ... also confirm this is not a duplicate request"}})
        r = provider().submit(mapped())
        assert not r.success and r.error_code == "DUPLICATE_IRN" and "already used" in r.error

    @responses.activate
    def test_error_inside_a_200_body_is_a_failure(self):
        token_ok()
        responses.post(POST, status=200, json={"errorCode": "422", "errorMessage": "Schema validation failed",
                                                "details": "InvoiceDate must be in YYYY-MM-DD format."})
        r = provider().submit(mapped())
        assert not r.success and "YYYY-MM-DD" in r.error

    @responses.activate
    def test_expired_token_is_renewed_once(self):
        token_ok()
        responses.post(POST, status=401, json={"error": "invalid_token"})
        token_ok()
        responses.post(POST, status=201, json=accepted())
        assert provider().submit(mapped()).success

    @responses.activate
    def test_business_id_looked_up_by_tin_when_not_configured(self, settings):
        settings.INTERSWITCH_BUSINESS_ID = ""
        token_ok()
        responses.get(f"{BASE}/Api/SwitchTax/searchTin/04702493-0001", json={"code": 200, "data": {
            "id": "entity-1", "businesses": [{"id": "9b7d1c2e-0000-4000-8000-123456789abc", "tin": "04702493-0001"}]}})
        responses.post(POST, status=201, json=accepted())
        r = provider().submit(mapped())
        assert r.success and r.payload["business_id"] == "9b7d1c2e-0000-4000-8000-123456789abc"

    def test_missing_supplier_phone_is_caught_before_sending(self):
        r = provider(company(phone="")).submit(mapped())
        assert not r.success and r.error_code == "PAYLOAD_INVALID" and "telephone" in r.error

    def test_wrong_total_is_never_sent(self):
        r = provider().submit(mapped(gross_amount=Decimal("1.00")))
        assert not r.success and r.error_code == "TOTAL_MISMATCH"

    def test_sandbox_guard(self, settings):
        settings.INTERSWITCH_ENVIRONMENT = "production"
        with pytest.raises(ProviderConfigError):
            provider().ensure_sandbox()


def test_helpers():
    assert normalise_phone("0803 123 4567") == "+2348031234567"
    assert normalise_phone("234-803-123-4567") == "+2348031234567"
    assert find_business_id([{"businesses": [{"business_id": "b1", "TIN": "1-1"}]}], "1-1") == "b1"


# ── Sage 200 / Excel through the real mappers ─────────────────

@pytest.mark.django_db
class TestThroughTheMappersAndCommand:

    def _company(self):
        from apps.core.models import ClientCompany
        return ClientCompany.objects.create(name="Link Options Systems Limited", tin="04702493-0001",
                                            address="Onikan, Lagos", email="ar@lo.test", phone="08030000000",
                                            mssql_server="x", mssql_database="y", nrs_service_id="E3A89069")

    def test_sage_record_40079_reconciles_to_the_kobo(self):
        from apps.sage200.field_mapper import Sage200FieldMapper
        co = self._company()
        raw = {"invoice_id": 40079, "invoice_number": "002", "invoice_date": "2022-01-10", "transaction_type": 1,
               "customer_name": "NIGERIA STOCK EXCHANGE", "gross_amount": 313643.43, "vat_amount": 21882.10,
               "net_amount": 291761.33, "invoice_discount_percent": 1.8569986697808831,
               "lines": [line(150000.0, n=1), line(100000.0, n=2), line(40000.0, n=3), line(7281.85, n=4)]}
        for l in raw["lines"]:
            l["unit_price_excl"] = l["unit_price"]
        m = Sage200FieldMapper(co, raw).map()
        payload = InterswitchProvider.from_settings(co).build_payload(m)
        assert payload_problems(payload) == []
        assert payload["legal_monetary_total"]["payable_amount"] == 313643.43
        assert len(payload["invoice_line"]) == 4                       # no merging needed at Interswitch

    @responses.activate
    def test_excel_command_dry_run_and_submit(self, tmp_path):
        from tests.test_excel.lo_fixture import workbook
        self._company()
        f = tmp_path / "September.xls"
        f.write_bytes(workbook(with_extras=False))

        out = StringIO()
        call_command("interswitch_sandbox", "excel", str(f), stdout=out)
        assert "2 of 2 invoice(s) would be accepted" in out.getvalue() and len(responses.calls) == 0

        token_ok()
        responses.post(POST, status=201, json=accepted("4521T1-E3A89069-20261110"))
        out = StringIO()
        call_command("interswitch_sandbox", "excel", str(f), "--submit", "--tag", "T1", "--limit", "1", stdout=out)
        assert "ACCEPTED IRN 4521T1-E3A89069-20261110" in out.getvalue()
        assert json.loads(responses.calls[1].request.body)["irn"].startswith("4521T1-E3A89069-")

    def test_submit_refused_outside_sandbox(self, tmp_path, settings):
        from tests.test_excel.lo_fixture import workbook
        self._company()
        settings.INTERSWITCH_ENVIRONMENT = "production"
        f = tmp_path / "September.xls"
        f.write_bytes(workbook(with_extras=False))
        with pytest.raises(CommandError, match="Refusing to submit"):
            call_command("interswitch_sandbox", "excel", str(f), "--submit", stdout=StringIO())


# ── Live Interswitch sandbox (opt-in) ─────────────────────────

@pytest.mark.skipif(os.getenv("INTERSWITCH_SANDBOX_LIVE") != "1",
                    reason="set INTERSWITCH_SANDBOX_LIVE=1 (and real INTERSWITCH_* in .env) to call the sandbox")
@pytest.mark.integration
@pytest.mark.django_db
def test_live_sandbox_invoice(settings):
    from importlib import reload
    from config.settings import base
    reload(base)
    for name in dir(base):
        if name.startswith("INTERSWITCH_"):
            setattr(settings, name, getattr(base, name))
    p = InterswitchProvider.from_settings(None)
    p.ensure_sandbox()
    from datetime import datetime
    m = mapped(invoice_number=f"LIVE{datetime.now():%H%M%S}")
    m["supplier_tin"] = os.getenv("INTERSWITCH_SANDBOX_TIN", m["supplier_tin"])
    with patch.object(InterswitchProvider, "_supplier", lambda self, mm: {
            "party_name": "Eagle sandbox test", "tin": m["supplier_tin"], "email": "test@example.com",
            "telephone": "+2348030000000", "business_description": None,
            "postal_address": {"street_name": "Test", "city_name": "Lagos", "postal_zone": "", "country": "NG"}}):
        r = p.submit(m)
    assert r.success, r.error
