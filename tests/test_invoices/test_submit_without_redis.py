"""
Dashboard 'Submit again' / 'Retry now' with Redis down.

`.delay()` with no broker retried for ~2 minutes and then returned a 500. Now the
submission runs in the request and the response says what happened.
"""
from unittest.mock import patch

import pytest
from django.urls import reverse

from apps.core.models import ClientCompany
from apps.invoices.models import Invoice, InvoiceStatus

pytestmark = pytest.mark.django_db


@pytest.fixture
def invoice():
    co = ClientCompany.objects.create(name="LO", tin="1-1", address="Lagos", email="a@b.c",
                                      mssql_server="x", mssql_database="y", firs_api_key="NGA_TEST_x")
    return Invoice.objects.create(
        client=co, sage_invoice_id="40079", sage_invoice_number="002", sage_account_ref="C",
        invoice_date="2026-09-01", supplier_tin="1-1", supplier_name="LO", supplier_address="Lagos",
        buyer_name="B", buyer_address="Lagos", net_amount=100, vat_amount=7.5, gross_amount=107.5,
        status=InvoiceStatus.FAILED, submission_attempts=1)


@pytest.fixture
def staff_client(client, django_user_model):
    client.force_login(django_user_model.objects.create_user("u", password="p", is_staff=True))
    return client


def _clear(invoice_id):
    Invoice.objects.filter(id=invoice_id).update(status=InvoiceStatus.WRITTEN_BACK, irn="IRN-NOW")
    return {"outcome": "cleared"}


@pytest.mark.parametrize("url", ["invoice-submit", "invoice-retry"])
def test_submits_now_when_redis_is_down(staff_client, invoice, broker_is_up, url):
    broker_is_up.return_value = False
    with patch("apps.invoices.tasks.InvoicePipeline", create=True), \
         patch("apps.invoices.pipeline.InvoicePipeline._process_single") as process, \
         patch("apps.invoices.tasks.submit_single_invoice.delay") as delay, \
         patch("apps.sage200.odbc_client.Sage200ODBCClient.get_invoice_by_id", return_value={"invoice_id": 40079}):
        process.side_effect = lambda raw, existing: _clear(existing.id)
        r = staff_client.post(_url(url, invoice))
    assert r.status_code == 200, r.content
    assert "IRN-NOW" in r.json()["message"] and "Redis is off" in r.json()["message"]
    delay.assert_not_called()


def test_queues_when_redis_is_up(staff_client, invoice):
    with patch("apps.invoices.tasks.submit_single_invoice.delay") as delay:
        delay.return_value.id = "task-1"
        r = staff_client.post(_url("invoice-submit", invoice))
    assert r.status_code == 202 and r.json()["task_id"] == "task-1"


def _url(name, invoice):
    from django.urls import NoReverseMatch
    try:
        return reverse(name, args=[invoice.id])
    except NoReverseMatch:
        action = "submit" if name.endswith("submit") else "retry"
        return f"/api/invoices/{invoice.id}/{action}/"
