"""
Excel → FIRS UBL Field Mapper
Converts a parsed Excel invoice row into the
structured dict needed by UBLInvoiceBuilder or DigiTaxInvoiceBuilder.

Input:  Row dict from ExcelParser
Output: Mapped dict same format as Sage200FieldMapper and Sage300FieldMapper
"""

import logging
from decimal import Decimal
from typing import Dict, Optional

from apps.firs.amounts import finalise_amounts
from apps.invoices.models import InvoiceType, DocumentType

logger = logging.getLogger("apps.excel_intake")

PEPPOL_CUSTOMIZATION = (
    "urn:cen.eu:en16931:2017#compliant"
    "#urn:fdc:peppol.eu:2017:poacc:billing:3.0"
)
PEPPOL_PROFILE = "urn:fdc:peppol.eu:2017:poacc:billing:01:1.0"


class ExcelFieldMapper:
    """
    Maps a parsed Excel row to the 55 FIRS UBL mandatory fields.

    Usage:
        mapper = ExcelFieldMapper(company, parsed_row)
        mapped = mapper.map()
    """

    def __init__(self, company, row: Dict):
        self.company = company
        self.row     = row

    def map(self) -> Dict:
        """
        Map Excel row fields to FIRS UBL format.
        Raises MappingError if required field is missing.
        """
        try:
            buyer_tin = str(self.row.get("buyer_tin") or "").strip()
            inv_type  = InvoiceType.B2B if buyer_tin else InvoiceType.B2C
            net       = Decimal(str(self.row.get("net_amount",   0) or 0))
            vat       = Decimal(str(self.row.get("vat_amount",   0) or 0))
            gross     = Decimal(str(self.row.get("gross_amount", 0) or 0))

            mapped = {
                # ── Invoice Header ──────────────────────────────
                "invoice_number":    self._invoice_number(),
                "invoice_date":      self._invoice_date(),
                "due_date":          None,
                "document_type":     DocumentType.INVOICE,
                "invoice_type":      inv_type,
                "currency_code":     "NGN",
                "tax_currency_code": "NGN",
                "customization_id":  PEPPOL_CUSTOMIZATION,
                "profile_id":        PEPPOL_PROFILE,

                # ── Supplier ────────────────────────────────────
                "supplier_tin":      self.company.tin,
                "supplier_name":     self.company.name,
                "supplier_address":  self.company.address,
                "supplier_city":     "",
                "supplier_country":  "NG",
                "supplier_postal":   "",

                # ── Buyer ───────────────────────────────────────
                "buyer_tin":     buyer_tin,
                "buyer_name":    str(self.row.get("buyer_name") or "Consumer").strip(),
                "buyer_address": str(self.row.get("buyer_address") or "").strip(),
                "buyer_city":    "",
                "buyer_country": "NG",
                "buyer_postal":  "",

                # ── Amounts ─────────────────────────────────────
                "net_amount":     net,
                "vat_amount":     vat,
                "gross_amount":   gross,
                "payable_amount": gross,

                # ── Payment ─────────────────────────────────────
                "payment_means_code": "30",

                # ── Lines ───────────────────────────────────────
                "lines": self._build_lines(),

                # ── Currency ────────────────────────────────────
                "original_currency": str(self.row.get("currency") or "NGN"),
                "exchange_rate":     None,
            }

            # Legacy 5% VAT -> 7.5%, lines reconciled to the sheet's net, VAT the
            # way NRS computes it. Sets net/VAT/gross from the result.
            finalise_amounts(mapped, invoice_net=net if net else None)
            inv_type = mapped["invoice_type"]

            logger.debug(
                f"[Excel Mapper] Mapped row {self.row.get('row_number')} | "
                f"{mapped['invoice_number']} | {inv_type}"
            )
            return mapped

        except Exception as e:
            raise MappingError(
                f"Failed to map row {self.row.get('row_number', '?')}: {e}"
            )

    def _invoice_number(self) -> str:
        val = str(self.row.get("invoice_number") or "").strip()
        if not val:
            raise MappingError(
                f"Row {self.row.get('row_number')}: Invoice number is blank"
            )
        return val

    def _invoice_date(self) -> str:
        val = self.row.get("invoice_date")
        if not val:
            raise MappingError(
                f"Row {self.row.get('row_number')}: Invoice date is blank"
            )
        return str(val)[:10]

    def _lines_from_sheet(self, parsed: list, vat_rate: float) -> list:
        """
        One e-invoice line per item, for files that carry their own line items
        (Link Options print-style sheets). Quantity x price always equals the line
        amount, and the lines' VAT adds up exactly to the invoice VAT: the last line
        takes whatever rounding is left over.
        """
        total_vat = round(float(self.row.get("vat_amount", 0) or 0), 2)
        lines, allocated = [], 0.0
        for i, line in enumerate(parsed, start=1):
            qty = float(line.get("quantity") or 1) or 1.0
            net = round(float(line.get("line_net_amount") or 0), 2)
            vat = round(total_vat - allocated, 2) if i == len(parsed) else round(net * vat_rate / 100, 2)
            allocated += vat
            lines.append({
                "line_number":     str(i),
                "description":     str(line.get("description") or "Services").strip(),
                "quantity":        qty,
                "unit_code":       line.get("unit_code", "EA"),
                "unit_price":      round(net / qty, 4),
                "line_net_amount": net,
                "vat_rate":        vat_rate,
                "vat_amount":      vat,
                "tax_category":    "S" if vat_rate > 0 else "Z",
                "tax_scheme":      "VAT",
            })
        return lines

    def _build_lines(self) -> list:
        # is-None check, not "or" — 0.0 is falsy in Python, so "x or 7.5"
        # would silently replace a genuine zero-rated VAT rate with 7.5.
        _raw_vat_rate = self.row.get("vat_rate")
        vat_rate = float(_raw_vat_rate) if _raw_vat_rate is not None else 7.5
        if self.row.get("lines"):
            return self._lines_from_sheet(self.row["lines"], vat_rate)
        qty      = float(self.row.get("quantity", 1)   or 1)
        price    = float(self.row.get("unit_price", 0) or 0)
        net      = float(self.row.get("net_amount", 0) or 0)
        vat      = float(self.row.get("vat_amount", 0) or 0)

        return [{
            "line_number":     "1",
            "description":     str(self.row.get("description") or "Services").strip(),
            "quantity":        qty,
            "unit_code":       self.row.get("unit_code", "EA"),
            "unit_price":      round(price, 4),
            "line_net_amount": round(net, 2),
            "vat_rate":        vat_rate,
            "vat_amount":      round(vat, 2),
            "tax_category":    "S" if vat_rate > 0 else "Z",
            "tax_scheme":      "VAT",
        }]


class MappingError(Exception):
    """Raised when a required field cannot be mapped from Excel row to FIRS UBL."""
    pass