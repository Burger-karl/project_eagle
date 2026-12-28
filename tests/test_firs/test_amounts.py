"""
NRS-exact amounts: what Eagle stores, what DigiTax computes and what NRS records must be
the same to the kobo. Figures in the Sage cases are real ones from the Link Options
Sage 200 database (records 3 and 40079).
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
import responses

from apps.firs.amounts import AmountMismatch, finalise_amounts, normalise_vat_rate, nrs_totals
from apps.firs.providers.digitax import DigiTaxProvider
from apps.sage200.odbc_client import Sage200ODBCClient

DIGITAX = "https://api.digitax.tech/ng/v1"


def line(net, qty=1, rate=7.5, price=None, n=1):
    return {"line_number": str(n), "description": f"Item {n}", "quantity": qty, "unit_code": "EA",
            "unit_price": price if price is not None else net / qty, "line_net_amount": net,
            "vat_rate": rate, "vat_amount": 0, "tax_category": "S" if rate else "Z"}


class TestVatRate:

    @pytest.mark.parametrize("given,expected", [(5, 7.5), (5.0, 7.5), ("5", 7.5), (0.05, 7.5),
                                                (7.5, 7.5), (0, 0), (None, 7.5)])
    def test_legacy_five_percent_becomes_seven_and_a_half(self, given, expected):
        assert float(normalise_vat_rate(given)) == expected


class TestFinalise:

    def test_five_percent_invoice_is_charged_seven_and_a_half(self):
        m = finalise_amounts({"lines": [line(47620.0, rate=5.0)]}, invoice_net=47620.0)
        assert m["lines"][0]["vat_rate"] == 7.5 and m["lines"][0]["tax_category"] == "S"
        assert (m["net_amount"], m["vat_amount"], m["gross_amount"]) == \
               (Decimal("47620.00"), Decimal("3571.50"), Decimal("51191.50"))

    def test_invoice_discount_is_spread_over_the_lines(self):
        # Sage 40079: lines 297,281.85, InvDisc 1.8569986697808831 %, posted net 291,761.33
        lines = [line(150000.0, n=1), line(100000.0, n=2), line(40000.0, n=3), line(7281.85, n=4)]
        m = finalise_amounts({"lines": lines}, invoice_net=291761.33, discount_percent=1.8569986697808831)
        assert sum(Decimal(str(l["line_net_amount"])) for l in m["lines"]) == Decimal("291761.33")
        assert m["vat_amount"] == Decimal("21882.10")          # = Sage's Tax_Amount
        assert m["gross_amount"] == Decimal("313643.43")       # = Sage's Debit

    def test_lines_that_do_not_add_up_are_refused(self):
        with pytest.raises(AmountMismatch, match="327,000.00"):
            finalise_amounts({"lines": [line(256000.0), line(71000.0), line(10000.0)]}, invoice_net=327000.0)

    def test_kobo_rounding_goes_on_the_last_line(self):
        m = finalise_amounts({"lines": [line(100.004), line(200.004)]}, invoice_net=300.01)
        assert m["net_amount"] == Decimal("300.01")

    def test_line_vat_adds_up_to_invoice_vat(self):
        m = finalise_amounts({"lines": [line(333.33, n=i) for i in range(1, 4)]})
        assert sum(Decimal(str(l["vat_amount"])) for l in m["lines"]) == m["vat_amount"] == Decimal("75.00")

    def test_zero_rated_and_standard_lines(self):
        m = finalise_amounts({"lines": [line(10000.0, rate=0), line(5000.0, rate=5)]}, invoice_net=15000)
        assert m["vat_amount"] == Decimal("375.00") and m["gross_amount"] == Decimal("15375.00")


class TestSageInvoicedLines:

    def test_uninvoiced_sales_order_line_is_dropped(self):
        # Sage record 3: the 10,000 "Sales - Services" line was never processed
        lines = [
            {"quantity": 8, "qty_invoiced": 8, "line_net_amount": 256000, "invoiced_net_amount": 256000},
            {"quantity": 2, "qty_invoiced": 2, "line_net_amount": 71000, "invoiced_net_amount": 71000},
            {"quantity": 1, "qty_invoiced": 0, "line_net_amount": 10000, "invoiced_net_amount": 0},
        ]
        kept = Sage200ODBCClient.invoiced_lines(lines)
        assert [l["line_net_amount"] for l in kept] == [256000, 71000]

    def test_documents_never_processed_keep_all_lines(self):
        lines = [{"quantity": 1, "qty_invoiced": 0, "line_net_amount": 10}]
        assert Sage200ODBCClient.invoiced_lines(lines) == lines

    @pytest.mark.django_db
    def test_sage_mapper_end_to_end_record_3(self):
        from apps.core.models import ClientCompany
        from apps.sage200.field_mapper import Sage200FieldMapper
        co = ClientCompany.objects.create(name="LO", tin="1-1", address="Lagos", email="a@b.c",
                                          mssql_server="x", mssql_database="y")
        raw = {"invoice_id": 3, "invoice_number": "001", "invoice_date": "2018-11-18", "transaction_type": 1,
               "customer_name": "NIGERIA STOCK EXCHANGE", "buyer_email": "ap@example.com",
               "gross_amount": 343350.0, "vat_amount": 16350.0, "net_amount": 327000.0,
               "invoice_discount_percent": 0.0,
               "lines": Sage200ODBCClient.invoiced_lines([
                   {"description": "Goods", "quantity": 8, "qty_invoiced": 8, "unit_price_excl": 32000,
                    "line_net_amount": 256000, "invoiced_net_amount": 256000, "vat_rate": 5.0},
                   {"description": "Goods", "quantity": 2, "qty_invoiced": 2, "unit_price_excl": 35500,
                    "line_net_amount": 71000, "invoiced_net_amount": 71000, "vat_rate": 5.0},
                   {"description": "Services", "quantity": 1, "qty_invoiced": 0, "unit_price_excl": 10000,
                    "line_net_amount": 10000, "invoiced_net_amount": 0, "vat_rate": 5.0}])}
        m = Sage200FieldMapper(co, raw).map()
        assert m["net_amount"] == Decimal("327000.00") and m["vat_amount"] == Decimal("24525.00")
        assert m["buyer_email"] == "ap@example.com"
        payload = DigiTaxProvider(credentials={"api_key": "NGA_TEST_x"}, base_url=DIGITAX).build_payload(m)
        assert nrs_totals(payload["items"])["payable"] == m["gross_amount"] == Decimal("351525.00")


class TestDigiTaxExactness:

    def setup_method(self):
        self.p = DigiTaxProvider(credentials={"api_key": "NGA_TEST_x"}, base_url=DIGITAX)
        self.p.retry_backoff = (0, 0, 0)

    def _mapped(self, lines, **over):
        m = {"invoice_number": "X1", "invoice_date": "2026-11-01", "invoice_type": "B2C",
             "document_type": "380", "lines": lines}
        finalise_amounts(m)
        m.update(over)
        return m

    def test_quantity_kept_when_price_is_exact(self):
        item = self.p.build_payload(self._mapped([line(256000.0, qty=8)]))["items"][0]
        assert (item["quantity"], item["unit_price"]) == (8.0, 32000.0)

    def test_inexact_price_sent_as_one_unit_of_the_line_total(self):
        item = self.p.build_payload(self._mapped([line(1000.0, qty=3)]))["items"][0]
        assert (item["quantity"], item["unit_price"]) == (1.0, 1000.0)
        assert "3 x" in item["item_description"]

    def test_zero_lines_are_left_out(self):
        items = self.p.build_payload(self._mapped([line(1000.0, n=1), line(0.0, n=2)]))["items"]
        assert len(items) == 1

    def test_payload_matches_invoice_total_to_the_kobo(self):
        m = self._mapped([line(333.33, n=1), line(333.33, n=2), line(333.34, qty=3, n=3)])
        assert nrs_totals(self.p.build_payload(m)["items"])["payable"] == m["gross_amount"]

    def test_lines_sharing_an_item_are_merged_exactly(self, settings):
        settings.DIGITAX_ITEM_ID, settings.DIGITAX_ITEM_IDS = "item_std", {}
        m = self._mapped([line(256000.0, qty=8, n=1), line(71000.0, qty=2, n=2)])
        payload = self.p.build_payload(m)
        assert len(payload["items"]) == 1                      # DigiTax: no duplicate item_id
        item = payload["items"][0]
        assert (item["quantity"], item["unit_price"]) == (1.0, 327000.0)
        assert "8 x Item 1" in item["item_description"] and "2 x Item 2" in item["item_description"]
        assert nrs_totals(payload["items"])["payable"] == m["gross_amount"]

    def test_mixed_vat_on_one_item_is_a_config_error(self, settings):
        settings.DIGITAX_ITEM_ID, settings.DIGITAX_ITEM_IDS = "item_std", {}
        r = self.p.submit(self._mapped([line(100.0, n=1), line(50.0, rate=0, n=2)]))
        assert not r.success and r.error_code == "APP_CONFIG" and "DIGITAX_ITEM_ID_ZERO_RATED" in r.error

    @responses.activate
    def test_mismatched_total_is_never_sent(self):
        m = self._mapped([line(1000.0)], gross_amount=Decimal("1080.00"))
        r = self.p.submit(m)
        assert not r.success and r.error_code == "TOTAL_MISMATCH" and "1,075.00" in r.error
        assert len(responses.calls) == 0


@pytest.mark.django_db
class TestReceiptsInThePipeline:

    def _setup(self):
        from apps.core.models import ClientCompany
        from apps.invoices.models import Invoice
        co = ClientCompany.objects.create(name="LO", tin="1-1", address="Lagos", email="a@b.c",
                                          mssql_server="x", mssql_database="y", firs_api_key="NGA_TEST_x")
        inv = Invoice.objects.create(
            client=co, sage_invoice_id="40001", sage_invoice_number="R1", sage_account_ref="C",
            invoice_date="2026-09-01", supplier_tin="1-1", supplier_name="LO", supplier_address="Lagos",
            buyer_name="B", buyer_address="Lagos", net_amount=100, vat_amount=0, gross_amount=100,
            document_type="381", status="FAILED", submission_attempts=1)
        return co, inv

    def test_new_receipt_is_skipped_and_never_saved(self):
        from apps.invoices.models import Invoice
        from apps.invoices.pipeline import InvoicePipeline
        co, _ = self._setup()
        with patch.object(DigiTaxProvider, "submit") as submit:
            out = InvoicePipeline(co)._process_single({"invoice_id": 40002, "tr_type_code": "CBAR"})
        assert out == "skipped" and not submit.called
        assert not Invoice.objects.filter(sage_invoice_id="40002").exists()

    def test_retrying_a_receipt_cancels_it(self):
        from apps.invoices.models import InvoiceStatus
        from apps.invoices.pipeline import InvoicePipeline
        co, inv = self._setup()
        with patch.object(DigiTaxProvider, "submit") as submit:
            InvoicePipeline(co)._process_single({"invoice_id": 40001, "tr_type_code": "CBAR"}, existing=inv)
        inv.refresh_from_db()
        assert not submit.called
        assert inv.status == InvoiceStatus.CANCELLED and inv.error_code == "NOT_AN_INVOICE"
        assert not inv.is_retryable
