"""
DigiTax sandbox readiness: Sage 200 and Excel invoices through the REAL DigiTax adapter.

Unlike tests/fake_app.py (which swaps the provider out), these tests run the real
mappers and the real DigiTaxProvider; only HTTP is mocked with `responses`. Every
payload is checked against the DigiTax schema rules in digitax_checks, so a payload
the sandbox would reject fails here first.

Live sandbox tests at the bottom are opt-in:
    DIGITAX_SANDBOX_LIVE=1  pytest -m integration tests/test_firs/test_digitax_sandbox.py
"""

import os
import re
from decimal import Decimal
from io import StringIO
from unittest.mock import patch

import pytest
import responses
from django.core.cache import cache
from django.core.management import CommandError, call_command

from apps.firs.providers import ProviderStatus
from apps.firs.providers.digitax import DigiTaxProvider
from apps.firs.providers.digitax_checks import expected_payable, payload_problems

DIGITAX = "https://api.digitax.tech/ng/v1"
SANDBOX_KEY = "NGA_TEST_unit-test-key"


@pytest.fixture(autouse=True)
def digitax_settings(settings):
    settings.DIGITAX_BASE_URL = DIGITAX
    settings.DIGITAX_API_KEY = SANDBOX_KEY
    settings.FIRS_API_KEY = ""
    settings.USE_FIRS_PRODUCTION = False
    settings.DIGITAX_ITEM_ID = "item_std"
    settings.DIGITAX_ITEM_IDS = {"STANDARD_VAT": "", "ZERO_VAT": "item_zero", "EXEMPTED": ""}
    settings.FIRS_DIGITAX_PARTY_ID = "party_default_b2c"
    settings.DIGITAX_PARTY_FALLBACK_EMAIL = "einvoice@example.com"
    cache.clear()
    return settings


def provider():
    p = DigiTaxProvider(credentials={"api_key": SANDBOX_KEY}, base_url=DIGITAX)
    p.retry_backoff = (0, 0, 0)
    return p


def mapped(**over):
    m = {
        "invoice_number": "INV-1", "invoice_date": "2026-09-14", "due_date": None,
        "document_type": "380", "invoice_type": "B2C", "buyer_tin": "", "buyer_name": "Walk-in",
        "buyer_address": "1 Marina", "buyer_city": "Lagos", "buyer_postal": "",
        "gross_amount": Decimal("1075.00"), "payment_means_code": "30",
        "lines": [{"line_number": "1", "description": "Support", "quantity": 1.0, "unit_code": "EA",
                   "unit_price": 1000.0, "line_net_amount": 1000.0, "vat_rate": 7.5,
                   "vat_amount": 75.0, "tax_category": "S"}],
    }
    m.update(over)
    return m


def signed(irn="IRN-OK", inv_id="invoice_1", **extra):
    return {"id": inv_id, "status": "COMPLETED", "invoice_reference_number": irn,
            "qr_code_data": "QR", "payable_amount": 1075.0, **extra}


# ── Codes the sandbox publishes ──────────────────────────────

class TestNRSCodes:

    @pytest.mark.parametrize("internal,nrs", [("380", "381"), ("381", "380"), ("383", "384")])
    def test_document_types_use_nrs_numbering(self, internal, nrs):
        # NRS: 381 Commercial Invoice, 380 Credit Note, 384 Debit Note
        assert provider().build_payload(mapped(document_type=internal))["invoice_type_code"] == nrs

    @pytest.mark.parametrize("cat,code,rate", [("S", "STANDARD_VAT", 0.075), ("Z", "ZERO_VAT", 0.0),
                                               ("E", "EXEMPTED", 0.0), ("ZERO_RATED_VAT", "ZERO_VAT", 0.0)])
    def test_tax_categories_are_nrs_codes(self, cat, code, rate):
        line = dict(mapped()["lines"][0], tax_category=cat, vat_rate=7.5 if cat == "S" else 0.0)
        item = provider().build_payload(mapped(lines=[line]))["items"][0]
        assert (item["tax_category_code"], item["tax_rate"]) == (code, rate)

    def test_zero_rated_line_uses_its_own_item(self):
        line = dict(mapped()["lines"][0], tax_category="Z", vat_rate=0.0)
        assert provider().build_payload(mapped(lines=[line]))["items"][0]["item_id"] == "item_zero"

    def test_line_description_is_sent(self):
        assert provider().build_payload(mapped())["items"][0]["item_description"] == "Support"

    def test_credit_note_references_original_irn_when_known(self):
        payload = provider().build_payload(mapped(document_type="381", original_irn="IRN-ORIG",
                                                  original_issue_date="2026-09-01"))
        assert payload["billing_document_reference"] == {"irn": "IRN-ORIG", "issue_date": "2026-09-01"}

    def test_checker_flags_old_codes(self):
        bad = provider().build_payload(mapped())
        bad["invoice_type_code"] = "383"
        bad["items"][0]["tax_category_code"] = "ZERO_RATED_VAT"
        problems = " ".join(payload_problems(bad))
        assert "383" in problems and "ZERO_RATED_VAT" in problems


# ── Status handling ──────────────────────────────────────────

class TestStatus:

    def test_pending_is_queued_not_validated(self):
        assert provider().normalise_status("PENDING") == ProviderStatus.CREATED

    @responses.activate
    def test_transmitted_at_means_transmitted(self):
        responses.get(f"{DIGITAX}/invoices/invoice_1",
                      json={"data": signed(transmitted_at="2026-11-10T10:00:00Z")})
        assert provider().get_status("invoice_1").provider_status == ProviderStatus.TRANSMITTED

    @responses.activate
    def test_http_201_with_failed_status_is_not_cleared(self):
        responses.post(f"{DIGITAX}/invoices", status=201, json={"data": {
            "id": "invoice_9", "status": "FAILED", "invoice_reference_number": "IRN-X",
            "failure_reason": "buyer TIN not found"}})
        r = provider().submit(mapped())
        assert not r.success and r.error_code == "NRS_REJECTED" and "buyer TIN" in r.error


# ── B2B buyer parties ────────────────────────────────────────

B2B = dict(invoice_type="B2B", buyer_tin="31569955-0001", buyer_name="Financial Reporting Council")


class TestParties:

    def test_b2c_uses_default_party(self):
        assert provider().build_payload(mapped())["party_id"] == "party_default_b2c"

    def test_b2b_never_falls_back_to_default_party(self):
        assert "party_id" not in provider().build_payload(mapped(**B2B))

    @responses.activate
    def test_b2b_finds_existing_party_by_tin_across_pages(self):
        responses.get(f"{DIGITAX}/parties", json={
            "cursor": {"next": "party_p1"}, "data": [{"id": "party_other", "tax_identification_number": "1-1"}]})
        responses.get(f"{DIGITAX}/parties", json={
            "cursor": {"next": ""}, "data": [{"id": "party_frc", "tax_identification_number": "31569955-0001"}]})
        responses.post(f"{DIGITAX}/invoices", status=201, json={"data": signed()})

        r = provider().submit(mapped(**B2B))
        assert r.success and r.payload["party_id"] == "party_frc"
        assert "after=party_p1" in responses.calls[1].request.url
        assert not [c for c in responses.calls if c.request.method == "POST" and c.request.url.endswith("/parties")]

    @responses.activate
    def test_b2b_creates_missing_party_once_then_caches(self):
        responses.get(f"{DIGITAX}/parties", json={"cursor": {}, "data": []})
        responses.post(f"{DIGITAX}/parties", status=201, json={"id": "party_new"})
        responses.post(f"{DIGITAX}/invoices", status=201, json={"data": signed()})

        p = provider()
        assert p.submit(mapped(**B2B)).payload["party_id"] == "party_new"
        assert p.submit(mapped(**B2B)).payload["party_id"] == "party_new"
        party_calls = [c for c in responses.calls if "/parties" in c.request.url]
        assert len(party_calls) == 2                       # one GET + one POST, then the cache
        import json
        body = json.loads(party_calls[1].request.body)
        assert body["tax_identification_number"] == "31569955-0001"
        assert body["email"] == "einvoice@example.com" and body["address"]["country_code"] == "NGA"

    @responses.activate
    def test_b2b_without_email_fails_before_sending_the_invoice(self, settings):
        settings.DIGITAX_PARTY_FALLBACK_EMAIL = ""
        responses.get(f"{DIGITAX}/parties", json={"cursor": {}, "data": []})
        r = provider().submit(mapped(**B2B))
        assert not r.success and r.error_code == "PARTY_ERROR" and "email" in r.error
        assert not [c for c in responses.calls if c.request.url.endswith("/invoices")]


# ── Sage 200: real mapper -> real adapter ────────────────────

def sage_company():
    from apps.core.models import ClientCompany
    return ClientCompany.objects.create(
        name="Link Options Systems Limited", tin="04702493-0001", address="Onikan, Lagos",
        email="a@b.com", mssql_server="x", mssql_database="y")


def sage_raw(**over):
    """Shape returned by Sage200ODBCClient.get_new_invoices()."""
    raw = {
        "invoice_id": 4521, "invoice_number": "IN004521", "invoice_date": "2026-09-14",
        "transaction_type": 1, "account_code": "CUS001", "customer_name": "Zenith Beverages Plc",
        "buyer_address1": "12 Adeola Odeku", "buyer_address2": "Victoria Island",
        "currency_code": "NGN", "gross_amount": 112500.0, "vat_amount": 7500.0, "net_amount": 105000.0,
        "lines": [
            {"line_number": 1, "description": "Network cabling", "quantity": 2, "unit_price_excl": 50000,
             "line_net_amount": 100000, "vat_amount": 7500, "vat_rate": 7.5, "unit_of_measure_id": 1},
            {"line_number": 2, "description": "Export service", "quantity": 1, "unit_price_excl": 5000,
             "line_net_amount": 5000, "vat_amount": 0, "vat_rate": 0, "unit_of_measure_id": 7},
        ],
    }
    raw.update(over)
    return raw


@pytest.mark.django_db
class TestSage200ToDigiTax:

    def _map(self, raw):
        from apps.sage200.field_mapper import Sage200FieldMapper
        return Sage200FieldMapper(sage_company(), raw).map()

    def test_b2c_invoice_payload_is_valid(self):
        m = self._map(sage_raw())
        payload = provider().build_payload(m)
        assert payload_problems(payload) == []
        assert payload["invoice_type_code"] == "381" and payload["invoice_kind"] == "B2C"
        assert expected_payable(payload) == float(m["gross_amount"])

    def test_zero_rated_sage_line_stays_zero_rated(self):
        items = provider().build_payload(self._map(sage_raw()))["items"]
        assert (items[1]["tax_category_code"], items[1]["tax_rate"]) == ("ZERO_VAT", 0.0)
        assert items[1]["price_unit"] == "XBX"

    def test_credit_note_goes_out_as_nrs_credit_note(self):
        payload = provider().build_payload(self._map(sage_raw(transaction_type=2)))
        assert payload["invoice_type_code"] == "380"

    @responses.activate
    def test_b2b_invoice_through_the_pipeline(self):
        from apps.invoices.models import BuyerTINMapping, Invoice, InvoiceStatus
        from apps.invoices.pipeline import InvoicePipeline

        co = sage_company()
        BuyerTINMapping.objects.create(client=co, sage_account_ref="CUS001",
                                       buyer_name="Zenith Beverages Plc", buyer_tin="31569955-0001")
        responses.get(f"{DIGITAX}/parties", json={"cursor": {}, "data": [
            {"id": "party_zenith", "tax_identification_number": "31569955-0001"}]})
        responses.post(f"{DIGITAX}/invoices", status=201, json={"data": signed(irn="IRN-SAGE")})

        pipe = InvoicePipeline(co)
        with patch.object(pipe.irn_writer, "write_irn"):
            assert pipe._process_single(sage_raw()) == "cleared"

        inv = Invoice.objects.get(sage_invoice_id="4521")
        assert inv.irn == "IRN-SAGE" and inv.status == InvoiceStatus.WRITTEN_BACK
        assert inv.ubl_payload["party_id"] == "party_zenith" and inv.ubl_payload["invoice_kind"] == "B2B"
        assert payload_problems(inv.ubl_payload) == []


# ── Excel: real parser -> real mapper -> real adapter ────────

@pytest.mark.django_db
class TestExcelToDigiTax:

    def _rows(self, data, name, co):
        from apps.excel_intake.parsing import get_parser
        return get_parser(data, name, client=co).parse().invoices

    def test_standard_xlsx_payloads_are_valid(self):
        from apps.excel_intake.excel_field_mapper import ExcelFieldMapper
        from tests.test_excel.test_excel_intake import make_sample_xlsx
        co = sage_company()
        rows = self._rows(make_sample_xlsx(), "invoices.xlsx", co)
        assert rows
        kinds = set()
        for row in rows:
            payload = provider().build_payload(ExcelFieldMapper(co, row).map())
            kinds.add(payload["invoice_kind"])
            problems = [p for p in payload_problems(payload) if "party_id" not in p]
            assert problems == [], (row.get("invoice_number"), problems)
        assert kinds == {"B2B", "B2C"}

    def test_link_options_xls_payloads_are_valid(self):
        from apps.excel_intake.excel_field_mapper import ExcelFieldMapper
        from tests.test_excel.lo_fixture import workbook
        co = sage_company()
        rows = self._rows(workbook(with_extras=False), "September.xls", co)
        assert len(rows) == 2
        for row in rows:
            m = ExcelFieldMapper(co, row).map()
            payload = provider().build_payload(m)
            assert payload_problems(payload) == []
            assert abs(expected_payable(payload) - float(m["gross_amount"])) <= 1.0

    @responses.activate
    def test_excel_pipeline_clears_rows_via_digitax(self):
        from apps.excel_intake.models import ExcelInvoice, ExcelRowStatus, ExcelUpload
        from apps.excel_intake.parsing import get_parser
        from apps.excel_intake.pipeline import ExcelPipeline
        from tests.test_excel.lo_fixture import workbook

        co = sage_company()
        upload = ExcelUpload.objects.create(client=co, method="UPLOAD", status="PENDING",
                                            original_filename="September.xls", file_size_bytes=1)
        n = iter(range(1, 100))
        responses.add_callback(responses.POST, f"{DIGITAX}/invoices", callback=lambda req: (
            201, {}, '{"data": {"id": "invoice_%d", "status": "COMPLETED", '
                     '"invoice_reference_number": "IRN-XLS-%d"}}' % ((i := next(n)), i)))

        ExcelPipeline(upload, get_parser(workbook(with_extras=False), "September.xls", client=co).parse()).run()

        rows = ExcelInvoice.objects.filter(upload=upload)
        assert {r.status for r in rows} == {ExcelRowStatus.CLEARED}
        assert all(r.irn.startswith("IRN-XLS-") and r.app_provider == "digitax" for r in rows)


# ── manage.py digitax_sandbox ────────────────────────────────

@pytest.mark.django_db
class TestSandboxCommand:

    def _xls(self, tmp_path):
        from tests.test_excel.lo_fixture import workbook
        f = tmp_path / "September.xls"
        f.write_bytes(workbook(with_extras=False))
        return str(f)

    @responses.activate
    def test_excel_dry_run_sends_nothing(self, tmp_path):
        sage_company()
        out = StringIO()
        call_command("digitax_sandbox", "excel", self._xls(tmp_path), stdout=out)
        text = out.getvalue()
        assert "NRS 381 Commercial Invoice" in text and "2 of 2 invoice(s) would be accepted" in text
        assert len(responses.calls) == 0

    def test_submit_refuses_a_live_key(self, tmp_path, settings):
        settings.DIGITAX_API_KEY = "NGA_LIVE_xyz"
        sage_company()
        with pytest.raises(CommandError, match="not a sandbox key"):
            call_command("digitax_sandbox", "excel", self._xls(tmp_path), "--submit", stdout=StringIO())

    def test_submit_refuses_production_mode(self, tmp_path, settings):
        settings.USE_FIRS_PRODUCTION = True
        sage_company()
        with pytest.raises(CommandError, match="FIRS_USE_PRODUCTION"):
            call_command("digitax_sandbox", "excel", self._xls(tmp_path), "--submit", stdout=StringIO())

    @responses.activate
    def test_excel_submit_reports_irns_and_saves_nothing(self, tmp_path):
        from apps.excel_intake.models import ExcelInvoice
        sage_company()
        responses.post(f"{DIGITAX}/invoices", status=201, json={"data": signed(irn="IRN-SBX")})
        out = StringIO()
        call_command("digitax_sandbox", "excel", self._xls(tmp_path), "--submit", "--tag", "T1", stdout=out)
        assert out.getvalue().count("ACCEPTED IRN IRN-SBX") == 2
        assert ExcelInvoice.objects.count() == 0
        import json
        assert json.loads(responses.calls[0].request.body)["trader_invoice_number"].endswith("-T1")

    @responses.activate
    def test_sage200_dry_run_from_odbc_rows(self):
        sage_company()
        out = StringIO()
        with patch("apps.sage200.odbc_client.Sage200ODBCClient.get_new_invoices",
                   return_value=[sage_raw()]) as pull:
            call_command("digitax_sandbox", "sage200", stdout=out)
        pull.assert_called_once_with(limit=1, after_id=None)
        assert "Invoice IN004521" in out.getvalue() and "1 of 1" in out.getvalue()
        assert len(responses.calls) == 0


# ── Live DigiTax sandbox (opt-in) ────────────────────────────

live = pytest.mark.skipif(os.getenv("DIGITAX_SANDBOX_LIVE") != "1",
                          reason="set DIGITAX_SANDBOX_LIVE=1 to call the real DigiTax sandbox")


@pytest.fixture
def live_provider(settings):
    """Real key and items from .env, never a live key."""
    from importlib import reload
    from config.settings import base
    reload(base)
    for name in ("DIGITAX_BASE_URL", "DIGITAX_API_KEY", "FIRS_API_KEY", "DIGITAX_ITEM_ID",
                 "DIGITAX_ITEM_IDS", "FIRS_DIGITAX_PARTY_ID", "DIGITAX_PARTY_FALLBACK_EMAIL"):
        setattr(settings, name, getattr(base, name))
    p = DigiTaxProvider.from_settings(None)
    if not p.is_sandbox_key:
        pytest.skip("configured DigiTax key is not a sandbox key")
    return p


def _tag():
    from datetime import datetime
    return datetime.now().strftime("%m%d%H%M%S")


@live
@pytest.mark.integration
@pytest.mark.django_db
def test_live_sandbox_excel_invoice(live_provider):
    from apps.excel_intake.excel_field_mapper import ExcelFieldMapper
    from apps.excel_intake.parsing import get_parser
    from tests.test_excel.lo_fixture import workbook
    co = sage_company()
    row = get_parser(workbook(with_extras=False), "September.xls", client=co).parse().invoices[0]
    m = ExcelFieldMapper(co, row).map()
    m["invoice_number"] = f"XL-{_tag()}"
    r = live_provider.submit(m)
    assert r.success, r.error
    assert re.match(r"^[\w-]+$", r.irn)


@live
@pytest.mark.integration
@pytest.mark.django_db
def test_live_sandbox_sage200_invoice(live_provider):
    from apps.sage200.field_mapper import Sage200FieldMapper
    m = Sage200FieldMapper(sage_company(), sage_raw(lines=sage_raw()["lines"][:1],
                                                    gross_amount=107500, vat_amount=7500)).map()
    m["invoice_number"] = f"SG-{_tag()}"
    r = live_provider.submit(m)
    assert r.success, r.error
    assert r.irn
