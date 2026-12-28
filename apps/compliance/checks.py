"""
Pre-submission validation of a mapped invoice, independent of the APP.

NITDA guideline Appendix 1 c(5): the SI verifies that mandatory fields are
completed, that tax and VAT are calculated correctly and that the invoice has
the required structure, before it is transmitted. Section 21 lists the
national schema's minimum content: invoice date, business name and address,
customer name and address, a unique invoice number, payment terms and a
description of what was supplied.

check_invoice(mapped) -> (problems, warnings)
    problems   stop the invoice: Eagle does not send it (error COMPLIANCE_CHECK)
    warnings   are recorded on the audit record and sent anyway

The APP adapters still run their own checks (digitax_checks, Interswitch
payload_problems); these are the ones every APP needs.
"""

from __future__ import annotations

import re
from collections import OrderedDict
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from typing import Dict, List, Tuple

from apps.firs.amounts import STANDARD_VAT_RATE, money, vat_on

INVOICE_TYPES = {"B2B", "B2C", "B2G"}
BUSINESS_TYPES = {"B2B", "B2G"}
DOCUMENT_TYPES = {"380": "invoice", "381": "credit note", "383": "debit note"}
VAT_RATES = {"S": {STANDARD_VAT_RATE}, "Z": {Decimal("0")}, "E": {Decimal("0")}}
IRN_PATTERN = re.compile(r"^[A-Za-z0-9]+-[A-Za-z0-9]+-\d{8}$")


def _blank(value) -> bool:
    return value is None or str(value).strip() == ""


def _decimal(value):
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return None


def _parse_date(value):
    if isinstance(value, (date, datetime)):
        return value
    try:
        return datetime.strptime(str(value)[:10], "%Y-%m-%d").date()
    except ValueError:
        return None


def check_invoice(mapped: Dict) -> Tuple[List[str], List[str]]:
    problems: List[str] = []
    warnings: List[str] = []

    # ── Header ────────────────────────────────────────────────
    if _blank(mapped.get("invoice_number")):
        problems.append("invoice number is missing")
    if _blank(mapped.get("invoice_date")) or _parse_date(mapped.get("invoice_date")) is None:
        problems.append(f"invoice date '{mapped.get('invoice_date')}' is missing or not a date")
    kind = str(mapped.get("invoice_type") or "").strip().upper()
    if kind not in INVOICE_TYPES:
        problems.append(f"invoice type '{kind}' is not B2B, B2C or B2G")
    doc_type = str(mapped.get("document_type") or "").strip()
    if doc_type not in DOCUMENT_TYPES:
        problems.append(f"document type '{doc_type}' is not 380 (invoice), 381 (credit note) or 383 (debit note)")
    currency = str(mapped.get("currency_code") or "NGN").strip().upper()
    if currency != "NGN":
        problems.append(f"currency is {currency}; NRS invoices are sent in NGN")
    if doc_type in ("381", "383") and _blank(mapped.get("original_irn")):
        warnings.append(f"{DOCUMENT_TYPES[doc_type]} does not reference the original invoice's IRN")
    if _blank(mapped.get("due_date")):
        warnings.append("no payment due date; the APP will use the issue date")

    # ── Parties ───────────────────────────────────────────────
    for field, label in (("supplier_tin", "supplier TIN"), ("supplier_name", "supplier name"),
                         ("supplier_address", "supplier address"), ("buyer_name", "customer name")):
        if _blank(mapped.get(field)):
            problems.append(f"{label} is missing")
    if kind in BUSINESS_TYPES and _blank(mapped.get("buyer_tin")):
        problems.append(f"{kind} invoice has no customer TIN")
    if _blank(mapped.get("buyer_address")):
        warnings.append("customer address is missing")

    # ── Lines ─────────────────────────────────────────────────
    lines = mapped.get("lines") or []
    if not lines:
        problems.append("invoice has no lines")
    described = 0
    groups: "OrderedDict[Tuple[str, Decimal], Decimal]" = OrderedDict()
    line_total = Decimal("0")
    for i, line in enumerate(lines, start=1):
        if _blank(line.get("description")):
            warnings.append(f"line {i} has no description")
        else:
            described += 1
        category = str(line.get("tax_category") or "S").strip().upper()
        rate = _decimal(line.get("vat_rate"))
        net = _decimal(line.get("line_net_amount"))
        qty = _decimal(line.get("quantity"))
        if net is None:
            problems.append(f"line {i} has no amount")
            continue
        if qty is not None and qty <= 0 and net > 0:
            warnings.append(f"line {i} quantity is {qty}")
        if category not in VAT_RATES:
            problems.append(f"line {i} VAT category '{category}' is not S, Z or E")
        elif rate is None or rate not in VAT_RATES[category]:
            allowed = " or ".join(f"{r}%" for r in sorted(VAT_RATES[category]))
            problems.append(f"line {i} VAT rate {line.get('vat_rate')}% does not fit category {category} ({allowed})")
        line_total += money(net)
        key = (category, rate if rate is not None else Decimal("0"))
        groups[key] = groups.get(key, Decimal("0")) + money(net)
    if lines and not described:
        problems.append("no line describes the goods or services supplied")

    # ── Totals ────────────────────────────────────────────────
    net, vat, gross = (_decimal(mapped.get(f)) for f in ("net_amount", "vat_amount", "gross_amount"))
    if None in (net, vat, gross):
        problems.append("invoice net, VAT or gross total is missing")
    elif lines:
        expected_vat = sum((Decimal("0") if cat == "E" else vat_on(amount, rate)
                            for (cat, rate), amount in groups.items()), Decimal("0"))
        if money(net) != line_total:
            problems.append(f"lines add up to {line_total:,.2f} but the invoice net is {money(net):,.2f}")
        if money(vat) != money(expected_vat):
            problems.append(f"VAT is {money(vat):,.2f} but the lines' VAT is {money(expected_vat):,.2f}")
        if money(gross) != money(net) + money(vat):
            problems.append(f"gross {money(gross):,.2f} is not net {money(net):,.2f} + VAT {money(vat):,.2f}")
        if money(gross) <= 0:
            problems.append(f"invoice total is {money(gross):,.2f}")
    return problems, warnings


def stamp_warnings(result) -> List[str]:
    """What is missing from an accepted invoice's NRS identifiers."""
    warnings = []
    if result.irn and not IRN_PATTERN.match(str(result.irn)):
        warnings.append(f"IRN {result.irn} is not in the NRS form InvoiceNo-ServiceID-YYYYMMDD")
    if not (result.qr_code or result.csid):
        warnings.append("NRS stamp (QR code / CSID) not returned yet; the status sync will fetch it")
    return warnings
