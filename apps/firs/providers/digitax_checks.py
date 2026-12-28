"""
Offline checks of a DigiTax POST /invoices payload.

Rules come from the DigiTax API reference (ng.docs.digitax.tech/reference/post_invoices)
and from the codes the sandbox publishes under /resources (checked 2026-11-10).
Used by `manage.py digitax_sandbox` before anything is sent, and by the tests,
so a payload that DigiTax would reject is caught without a network call.
"""

from typing import Any, Dict, List

# GET /resources/invoice-types (NRS numbering; 381 is a commercial invoice)
NRS_INVOICE_TYPES = {
    "381": "Commercial Invoice", "380": "Credit Note", "384": "Debit Note",
    "385": "Self Billed Invoice", "386": "Factored Invoice", "388": "Statement of Account",
    "389": "Purchase Order", "390": "Proforma Invoice", "392": "Consignment Invoice",
    "393": "Self-billed Credit Note", "394": "Self-billed Invoice Debit Note",
    "395": "Credit Note Request", "396": "Invoice Request", "397": "Final Settlement",
    "399": "Bill of Lading", "400": "Waybill", "402": "Shipping Instructions",
    "404": "Certificate of Origin", "406": "Customs Declaration", "408": "Packing List",
}

# GET /resources/tax-categories: the VAT ones, with the rate DigiTax enforces (None = no fixed rate)
VAT_CATEGORY_RATES = {"STANDARD_VAT": 0.075, "ZERO_VAT": 0.0, "EXEMPTED": None}

REQUIRED = ("invoice_date", "issue_date", "invoice_type_code", "document_currency_code",
            "items", "trader_invoice_number", "invoice_kind")


def payload_problems(payload: Dict[str, Any]) -> List[str]:
    """Every reason DigiTax would reject this payload that can be seen offline. Empty = looks valid."""
    problems = [f"missing required field '{f}'" for f in REQUIRED if payload.get(f) in (None, "", [])]

    code = str(payload.get("invoice_type_code", ""))
    if code and code not in NRS_INVOICE_TYPES:
        problems.append(f"invoice_type_code '{code}' is not an NRS invoice type")

    kind = payload.get("invoice_kind")
    if kind not in ("B2B", "B2C", "B2G"):
        problems.append(f"invoice_kind '{kind}' must be B2B, B2C or B2G")
    if kind in ("B2B", "B2G") and not payload.get("party_id"):
        problems.append(f"{kind} invoice has no party_id (the buyer)")

    number = str(payload.get("trader_invoice_number", ""))
    if len(number) > 30:
        problems.append(f"trader_invoice_number is {len(number)} characters (max 30)")

    for i, item in enumerate(payload.get("items") or [], start=1):
        where = f"line {i}"
        if not item.get("item_id"):
            problems.append(f"{where}: no item_id")
        if float(item.get("quantity", 0)) < 0:
            problems.append(f"{where}: quantity is negative")
        if float(item.get("unit_price", 0)) < 0.01:
            problems.append(f"{where}: unit_price {item.get('unit_price')} is below the 0.01 minimum")
        rate = float(item.get("tax_rate", -1))
        if not 0 <= rate <= 1:
            problems.append(f"{where}: tax_rate {rate} is outside 0-1")
        cat = item.get("tax_category_code")
        if cat not in VAT_CATEGORY_RATES:
            problems.append(f"{where}: tax_category_code '{cat}' is not an NRS VAT category")
        elif VAT_CATEGORY_RATES[cat] is not None and abs(rate - VAT_CATEGORY_RATES[cat]) > 1e-9:
            problems.append(f"{where}: {cat} requires tax_rate {VAT_CATEGORY_RATES[cat]}, got {rate}")

    ids = [item.get("item_id") for item in payload.get("items") or []]
    for dup in sorted({i for i in ids if ids.count(i) > 1}):
        problems.append(f"item_id {dup} appears more than once (DigiTax: duplicate item found in request)")

    for pm in payload.get("payment_means") or []:
        if not pm.get("payment_means_code") or not pm.get("payment_due_date"):
            problems.append("payment_means entry needs payment_means_code and payment_due_date")
    return problems


def expected_payable(payload: Dict[str, Any]) -> float:
    """What DigiTax will compute as payable_amount from the lines (qty x price, plus VAT)."""
    from apps.firs.amounts import nrs_totals
    return float(nrs_totals(payload.get("items") or [])["payable"])
