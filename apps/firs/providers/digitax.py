"""
DigiTax APP adapter.

Payload rules here are the ones proven against the DigiTax sandbox
(invoices COMPLETED with live IRNs) and the codes the sandbox itself
publishes under /resources (checked 2026-11-10):

    - POST /invoices only. The buyer is referenced by `party_id`; this
      endpoint has no inline party fields.
    - B2B / B2G: the buyer's party is looked up by TIN (GET /parties) or
      created (POST /parties) at submit time, so the IRN names the real
      buyer. B2C uses the configured default party, if any.
    - every line reuses a permanent DigiTax item_id (item_code must be
      unique per account, so we never create items per submission)
    - invoice_date and issue_date are both TODAY — NRS rejects back-dating;
      the original accounting date is preserved in `notes`
    - tax_rate is a decimal 0–1 (0.075 for 7.5%)
    - NRS invoice type codes are NOT the UN/CEFACT ones the middleware uses
      internally: NRS 381 = Commercial Invoice, 380 = Credit Note,
      384 = Debit Note (GET /resources/invoice-types)
    - VAT categories are STANDARD_VAT, ZERO_VAT and EXEMPTED
      (GET /resources/tax-categories)

Auth: X-API-Key header. Sandbox and live share one base URL; the key decides
which business (sandbox or LIVE) the call lands in. Sandbox keys start with
"NGA_TEST".
"""

from __future__ import annotations

import hashlib
import logging
from datetime import date
from decimal import Decimal
from typing import Any, Dict, Optional

from django.conf import settings
from django.core.cache import cache

from apps.firs.amounts import exact_quantity_and_price, money, nrs_totals
from apps.firs.providers.base import (
    AccessPointProvider, ProviderConfigError, ProviderStatus, SubmissionResult,
)
from apps.firs.providers.registry import register_provider

logger = logging.getLogger("apps.firs")

SANDBOX_KEY_PREFIX = "NGA_TEST"

# Middleware tax_category -> DigiTax/NRS tax_category_code.
# Old spellings (ZERO_RATED_VAT, VAT_EXEMPT) are not NRS codes; they are kept
# only as input aliases so stored data still maps to a valid code.
TAX_CATEGORY_MAP = {
    "S":              "STANDARD_VAT",
    "Z":              "ZERO_VAT",
    "E":              "EXEMPTED",
    "STANDARD_VAT":   "STANDARD_VAT",
    "ZERO_VAT":       "ZERO_VAT",
    "EXEMPTED":       "EXEMPTED",
    "ZERO_RATED_VAT": "ZERO_VAT",
    "VAT_EXEMPT":     "EXEMPTED",
}

# Middleware document_type (UN/CEFACT, see apps.invoices.models.DocumentType)
# -> NRS invoice_type_code. NRS numbers these differently.
DOCUMENT_TYPE_MAP = {
    "380": "381",   # Commercial Invoice
    "381": "380",   # Credit Note
    "383": "384",   # Debit Note
}

# DigiTax invoice.status is one of DRAFT, PENDING, FAILED, COMPLETED.
# PENDING = queued at DigiTax waiting on NRS (not yet validated).
STATUS_MAP = {
    "DRAFT":       ProviderStatus.CREATED,
    "CREATED":     ProviderStatus.CREATED,
    "PENDING":     ProviderStatus.CREATED,
    "VALIDATED":   ProviderStatus.VALIDATED,
    "SIGNED":      ProviderStatus.SIGNED,
    "COMPLETE":    ProviderStatus.SIGNED,
    "COMPLETED":   ProviderStatus.SIGNED,
    "TRANSMITTED": ProviderStatus.TRANSMITTED,
    "FAILED":      ProviderStatus.FAILED,
    "REJECTED":    ProviderStatus.FAILED,
    "ERROR":       ProviderStatus.FAILED,
}

BUSINESS_KINDS = {"B2B", "B2G"}
PARTY_CACHE_SECONDS = 24 * 3600


class PartyError(Exception):
    """The buyer's DigiTax party could not be found or created."""


@register_provider("digitax")
class DigiTaxProvider(AccessPointProvider):

    @classmethod
    def from_settings(cls, company=None) -> "DigiTaxProvider":
        api_key = (
            (getattr(company, "firs_api_key", "") if company is not None else "")
            or getattr(settings, "DIGITAX_API_KEY", "")
            or getattr(settings, "FIRS_API_KEY", "")
        )
        if not api_key:
            raise ProviderConfigError(
                "DigiTax API key is not configured. Set ClientCompany.firs_api_key "
                "or DIGITAX_API_KEY / FIRS_API_KEY in .env."
            )
        return cls(
            credentials={"api_key": api_key},
            base_url=getattr(settings, "DIGITAX_BASE_URL", "https://api.digitax.tech/ng/v1"),
            production=getattr(settings, "USE_FIRS_PRODUCTION", False),
        )

    def auth_headers(self) -> Dict[str, str]:
        return {"X-API-Key": self.credentials["api_key"]}

    @property
    def is_sandbox_key(self) -> bool:
        """True when the API key belongs to a DigiTax SANDBOX business."""
        return str(self.credentials.get("api_key", "")).upper().startswith(SANDBOX_KEY_PREFIX)

    # ── Payload ───────────────────────────────────────────────

    def build_payload(self, mapped: Dict[str, Any]) -> Dict[str, Any]:
        """Pure: never calls DigiTax. A B2B buyer's party_id is added by submit()."""
        invoice_type   = str(mapped.get("invoice_type", "B2C")).strip().upper()
        invoice_number = str(mapped.get("invoice_number", "")).strip()
        raw_doc_type   = str(mapped.get("document_type", "380")).strip()
        due_date       = mapped.get("due_date")
        original_date  = str(mapped.get("invoice_date", ""))[:10]
        today          = date.today().isoformat()

        payload: Dict[str, Any] = {
            "invoice_date":           today,
            "issue_date":             today,
            "invoice_type_code":      DOCUMENT_TYPE_MAP.get(raw_doc_type, raw_doc_type),
            "document_currency_code": "NGN",
            "trader_invoice_number":  invoice_number[:30],
            "invoice_kind":           invoice_type,
            "notes":                  f"Invoice {invoice_number} (original date: {original_date})",
            "items":                  self._build_items(mapped),
            "payment_means": [{
                "payment_means_code": str(mapped.get("payment_means_code", "30")),
                "payment_due_date":   str(due_date)[:10] if due_date else today,
            }],
        }
        if due_date:
            payload["due_date"] = str(due_date)[:10]

        # Credit / debit notes must point at the invoice they adjust, when known.
        original_irn = str(mapped.get("original_irn") or "").strip()
        if original_irn:
            payload["billing_document_reference"] = {
                "irn":        original_irn,
                "issue_date": str(mapped.get("original_issue_date") or original_date)[:10],
            }

        party_id = self._explicit_party_id(mapped, invoice_type)
        if party_id:
            payload["party_id"] = party_id
        return payload

    def _explicit_party_id(self, mapped: Dict[str, Any], invoice_type: str) -> str:
        """party_id given on the mapped invoice, else the default party for consumer invoices."""
        explicit = str(mapped.get("party_id") or mapped.get("buyer_party_id") or "").strip()
        if explicit:
            return explicit
        if invoice_type in BUSINESS_KINDS and str(mapped.get("buyer_tin") or "").strip():
            return ""  # resolved from the buyer's TIN in submit(); never the shared default
        return str(getattr(settings, "FIRS_DIGITAX_PARTY_ID", "") or "").strip()

    def _item_id_for(self, tax_category_code: str) -> str:
        per_category = getattr(settings, "DIGITAX_ITEM_IDS", {}) or {}
        item_id = per_category.get(tax_category_code) or getattr(settings, "DIGITAX_ITEM_ID", "")
        if not item_id:
            raise ProviderConfigError(
                "No DigiTax item_id configured. Set DIGITAX_ITEM_ID (and optionally "
                "DIGITAX_ITEM_ID_ZERO_RATED / DIGITAX_ITEM_ID_EXEMPT) in .env."
            )
        return item_id

    def _build_items(self, mapped: Dict[str, Any]):
        items = []
        for line in mapped.get("lines", []) or []:
            vat_rate = line.get("vat_rate", 7.5)
            vat_rate = 7.5 if vat_rate is None or vat_rate == "" else float(vat_rate)
            tax_rate = round(vat_rate / 100, 6) if vat_rate > 1 else round(vat_rate, 6)
            tax_category_code = TAX_CATEGORY_MAP.get(str(line.get("tax_category", "S")), "STANDARD_VAT")
            if tax_category_code == "EXEMPTED":
                tax_rate = 0.0

            quantity = float(line.get("quantity", 1) or 1)
            unit_price = round(float(line.get("unit_price", 0) or 0), 2)
            description = str(line.get("description") or "").strip()

            # DigiTax computes the line as quantity x unit price (to the kobo), so send a
            # pair whose product is exactly the line's net; NRS then records our amount.
            line_net = line.get("line_net_amount")
            if line_net not in (None, ""):
                if money(line_net) <= 0:
                    continue  # free / zero line: adds nothing, and DigiTax rejects price 0
                exact = exact_quantity_and_price(quantity, line_net)
                if exact:
                    quantity, unit_price = exact
                else:  # e.g. 3 x 333.333: send it as one unit of the line total
                    description = f"{description} ({quantity:g} x {float(line.get('unit_price') or 0):,.4f})".strip()
                    quantity, unit_price = 1.0, float(money(line_net))

            item = {
                "item_id":           self._item_id_for(tax_category_code),
                "quantity":          quantity,
                "unit_price":        unit_price,
                "tax_rate":          tax_rate,
                "tax_category_code": tax_category_code,
                "price_unit":        str(line.get("unit_code", "H87") or "H87"),
            }
            if description:
                item["item_description"] = description[:255]
            item["_label"] = f"{float(line.get('quantity') or 1):g} x {description or 'item'}"
            items.append(item)
        if not items:
            logger.warning("[digitax] Invoice %s has no lines", mapped.get("invoice_number"))
        return self._merge_by_item(items)

    @staticmethod
    def _merge_by_item(items):
        """
        DigiTax rejects an invoice that lists the same item_id twice ("duplicate item found
        in request"). Lines sharing an item become one line: quantity 1 at their exact total,
        with the original lines kept in the description. Totals and VAT are unchanged.
        """
        groups = {}
        for item in items:
            groups.setdefault(item["item_id"], []).append(item)
        merged = []
        for item_id, group in groups.items():
            if len({(g["tax_category_code"], g["tax_rate"]) for g in group}) > 1:
                raise ProviderConfigError(
                    f"Lines with different VAT categories all use DigiTax item {item_id}. Each category "
                    "needs its own item: set DIGITAX_ITEM_ID_ZERO_RATED / DIGITAX_ITEM_ID_EXEMPT "
                    "(manage.py digitax_sandbox create-item --category ZERO_VAT)."
                )
            if len(group) == 1:
                group[0].pop("_label", None)
                merged.append(group[0])
                continue
            total = sum((money(Decimal(str(g["quantity"])) * Decimal(str(g["unit_price"]))) for g in group),
                        Decimal("0"))
            first = group[0]
            merged.append({
                "item_id":           item_id,
                "quantity":          1.0,
                "unit_price":        float(total),
                "tax_rate":          first["tax_rate"],
                "tax_category_code": first["tax_category_code"],
                "price_unit":        first["price_unit"],
                "item_description":  "; ".join(g["_label"] for g in group)[:255],
            })
        return merged

    # ── Parties (B2B / B2G buyers) ────────────────────────────

    def _party_cache_key(self, tin: str) -> str:
        key_hash = hashlib.sha256(self.credentials["api_key"].encode()).hexdigest()[:12]
        return f"digitax:party:{key_hash}:{tin}"

    @staticmethod
    def _norm_tin(tin: Any) -> str:
        return "".join(str(tin or "").split()).upper()

    def find_party(self, tin: str) -> Optional[str]:
        """Return the id of the existing DigiTax party with this TIN, or None."""
        wanted = self._norm_tin(tin)
        after = None
        for _ in range(int(getattr(settings, "DIGITAX_PARTY_SCAN_PAGES", 25))):
            params = {"page_size": 20}
            if after:
                params["after"] = after
            r = self._request("GET", "/parties", params=params)
            if not r.get("success"):
                raise PartyError(f"Could not list DigiTax parties: {r.get('error')}")
            body = r.get("data") or {}
            for party in body.get("data") or []:
                if self._norm_tin(party.get("tax_identification_number")) == wanted:
                    return str(party.get("id") or "") or None
            after = (body.get("cursor") or {}).get("next")
            if not after:
                return None
        return None

    def create_party(self, mapped: Dict[str, Any]) -> str:
        tin = str(mapped.get("buyer_tin") or "").strip()
        name = str(mapped.get("buyer_name") or "").strip()
        email = (str(mapped.get("buyer_email") or "").strip()
                 or str(getattr(settings, "DIGITAX_PARTY_FALLBACK_EMAIL", "") or "").strip())
        if not name:
            raise PartyError(f"Buyer TIN {tin} has no buyer name; DigiTax needs one to create the party.")
        if not email:
            raise PartyError(
                f"Buyer {name} ({tin}) is not yet a DigiTax party and has no email address. "
                "DigiTax requires one: set DIGITAX_PARTY_FALLBACK_EMAIL in .env, or create the "
                "party in the DigiTax dashboard."
            )
        address = str(mapped.get("buyer_address") or "").strip()
        city = str(mapped.get("buyer_city") or "").strip()
        body = {
            "tax_identification_number": tin,
            "name":  name,
            "email": email,
            "address": {
                "street_name":  address or city or "Lagos",
                "city_name":    city or "Lagos",
                "postal_zone":  str(mapped.get("buyer_postal") or "").strip() or "100001",
                "country_code": "NGA",
            },
        }
        r = self._request("POST", "/parties", json=body)
        if not r.get("success"):
            raise PartyError(f"Could not create DigiTax party for {name} ({tin}): {r.get('error')}")
        party_id = str(self._unwrap(r.get("data")).get("id") or "")
        if not party_id:
            raise PartyError(f"DigiTax created a party for {tin} but returned no id")
        logger.info("[digitax] Created party %s for buyer TIN %s", party_id, tin)
        return party_id

    def resolve_party_id(self, mapped: Dict[str, Any]) -> str:
        """party_id for a B2B/B2G buyer: cached, else found by TIN, else created."""
        tin = self._norm_tin(mapped.get("buyer_tin"))
        key = self._party_cache_key(tin)
        party_id = cache.get(key)
        if party_id:
            return party_id
        party_id = self.find_party(tin) or self.create_party(mapped)
        cache.set(key, party_id, PARTY_CACHE_SECONDS)
        return party_id

    # ── Operations ────────────────────────────────────────────

    def normalise_status(self, raw_status: str) -> str:
        return STATUS_MAP.get(str(raw_status or "").strip().upper(), ProviderStatus.UNKNOWN)

    def _to_result(self, response: Dict[str, Any], payload: Dict[str, Any]) -> SubmissionResult:
        if not response.get("success"):
            return SubmissionResult(
                success=False, provider=self.name, payload=payload,
                raw=response.get("data"), error=response.get("error"),
                error_code=self._error_code(response),
                status_code=response.get("status_code"),
                duration_ms=response.get("duration_ms"),
                provider_status=ProviderStatus.FAILED,
            )
        data = self._unwrap(response.get("data"))
        status = self.normalise_status(data.get("status", ""))
        if status == ProviderStatus.SIGNED and data.get("transmitted_at"):
            status = ProviderStatus.TRANSMITTED
        return SubmissionResult(
            success=True, provider=self.name, payload=payload,
            irn=data.get("invoice_reference_number") or data.get("irn") or "",
            csid=data.get("csid") or data.get("cryptographic_stamp") or "",
            qr_code=data.get("qr_code_data") or data.get("qr_code") or "",
            provider_invoice_id=str(data.get("id") or ""),
            provider_status=status,
            raw=data, status_code=response.get("status_code"),
            duration_ms=response.get("duration_ms"),
        )

    def submit(self, mapped: Dict[str, Any]) -> SubmissionResult:
        try:
            payload = self.build_payload(mapped)
            if "party_id" not in payload and str(payload.get("invoice_kind")) in BUSINESS_KINDS \
                    and str(mapped.get("buyer_tin") or "").strip():
                payload["party_id"] = self.resolve_party_id(mapped)
        except ProviderConfigError as exc:
            return SubmissionResult(success=False, provider=self.name, error=str(exc),
                                    error_code="APP_CONFIG", provider_status=ProviderStatus.FAILED)
        except PartyError as exc:
            return SubmissionResult(success=False, provider=self.name, error=str(exc),
                                    error_code="PARTY_ERROR", provider_status=ProviderStatus.FAILED)
        except Exception as exc:  # noqa: BLE001 — bad mapped data must not crash the pipeline
            return SubmissionResult(success=False, provider=self.name,
                                    error=f"Payload build failed: {exc!r}",
                                    error_code="PAYLOAD_ERROR", provider_status=ProviderStatus.FAILED)

        mismatch = self.total_mismatch(payload, mapped)
        if mismatch:
            return SubmissionResult(success=False, provider=self.name, payload=payload, error=mismatch,
                                    error_code="TOTAL_MISMATCH", provider_status=ProviderStatus.FAILED)

        result = self._to_result(self._request("POST", "/invoices", json=payload), payload)
        if result.success and isinstance(result.raw, dict) and result.raw.get("payable_amount") is not None \
                and mapped.get("gross_amount") not in (None, "") \
                and money(result.raw["payable_amount"]) != money(mapped["gross_amount"]):
            logger.error("[digitax] %s: NRS recorded payable %s but the invoice total is %s",
                         mapped.get("invoice_number"), result.raw["payable_amount"], mapped["gross_amount"])
        if result.success and result.provider_status == ProviderStatus.FAILED:
            # HTTP 201 but NRS already rejected it: an IRN alone must not count as cleared.
            raw = result.raw if isinstance(result.raw, dict) else {}
            reason = raw.get("failure_reason") or raw.get("errors") or raw.get("message") or "status FAILED"
            result.success = False
            result.error = f"NRS rejected the invoice: {reason}"
            result.error_code = "NRS_REJECTED"
        return result

    def ensure_sandbox(self) -> None:
        super().ensure_sandbox()
        if not self.is_sandbox_key:
            raise ProviderConfigError("The DigiTax key in use is not a sandbox key (sandbox keys start with "
                                      "NGA_TEST). Check ClientCompany.firs_api_key and DIGITAX_API_KEY.")

    def offline_problems(self, payload: Dict[str, Any], mapped: Dict[str, Any]) -> list:
        from apps.firs.providers.digitax_checks import payload_problems
        buyer_tin = str(mapped.get("buyer_tin") or "").strip()
        problems = [p for p in payload_problems(payload)  # a B2B party is resolved from the TIN at submit
                    if not (p.endswith("has no party_id (the buyer)") and buyer_tin)]
        mismatch = self.total_mismatch(payload, mapped)
        return problems + ([mismatch] if mismatch else [])

    def payload_total(self, payload: Dict[str, Any]):
        return nrs_totals(payload.get("items") or [])["payable"]

    @staticmethod
    def total_mismatch(payload: Dict[str, Any], mapped: Dict[str, Any]) -> str:
        """Why DigiTax would record a different total than the invoice; '' when they match to the kobo."""
        gross = mapped.get("gross_amount")
        if gross in (None, ""):
            return ""
        nrs = nrs_totals(payload.get("items") or [])["payable"]
        if nrs == money(gross):
            return ""
        return (f"DigiTax would record {nrs:,.2f} but the invoice total is {money(gross):,.2f}. "
                "Not sent. Check the invoice's lines and VAT.")

    def get_status(self, provider_invoice_id: str) -> SubmissionResult:
        return self._to_result(self._request("GET", f"/invoices/{provider_invoice_id}"), {})

    def health_check(self) -> Dict[str, Any]:
        r = self._request("GET", "/invoices?page=1&per_page=1", attempts=1, timeout=(4, 8))  # a ping, not a submission
        return {"success": r["success"], "provider": self.name, "base_url": self.base_url,
                "environment": "sandbox" if self.is_sandbox_key else "LIVE",
                "detail": r.get("error") or "authenticated"}
