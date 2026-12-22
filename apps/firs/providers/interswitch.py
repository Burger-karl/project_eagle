"""
Interswitch APP adapter (SwitchTax API).

Built from Interswitch's official "NRS E-Invoicing" API documentation
(docs.interswitchgroup.com/docs/nrs-e-invoicing, updated 2026-10-16):

    POST {base}/Api/SwitchTax/Token        {"ClientId", "ClientSecret"} -> {"Token", "expires_in": 3600}
    POST {base}/Api/SwitchTax/postInvoice  full NRS invoice JSON (snake_case), Bearer token
         -> {"code": 201, "message": "Transmitted successfully",
             "data": {"IRN", "PostingDateTime", "QRCodeData"}}
    GET  {base}/Api/SwitchTax/searchTin/{tin}                      NRS entity/business by TIN
    POST {base}/Api/SwitchTax/RegisterTaxpayerAggregator          {"tin", "AggregatorId"}
    GET  {base}/Api/SwitchTax/GetAggregatorTaxPayers/{aggregatorId}

How it differs from DigiTax:
    - WE build the IRN: InvoiceNo-ServiceId-YYYYMMDD. ServiceId is the taxpayer's
      NRS Service ID; business_id is its NRS business UUID (ClientCompany.nrs_*).
    - We send every amount (line totals, VAT per category, monetary totals), so
      the payload carries exactly the invoice's figures.
    - Lines carry their own classification (hsn_code/product_category, or
      isic_code/service_category for services); there is no item catalogue.
    - The response is final ("Transmitted successfully"); there is no status
      endpoint to poll. Duplicate IRNs are rejected (IRN = idempotency key).
    - One Interswitch client (an "Aggregator") submits for every taxpayer it has
      registered, so credentials are global (.env); taxpayers are per TIN.
    - Sandbox vs production is a per-taxpayer state (MoveToProduction), not a
      different key. The sandbox base URL comes from Interswitch onboarding.
"""

from __future__ import annotations

import hashlib
import logging
import re
from collections import OrderedDict
from decimal import Decimal
from typing import Any, Dict, List, Optional

import requests
from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

from apps.firs.amounts import exact_quantity_and_price, money, vat_on
from apps.firs.providers.base import (
    AccessPointProvider, ProviderConfigError, ProviderStatus, SubmissionResult,
)
from apps.firs.providers.registry import register_provider

logger = logging.getLogger("apps.firs")

PATHS = {
    "token":     "/Api/SwitchTax/Token",
    "invoice":   "/Api/SwitchTax/postInvoice",
    "search":    "/Api/SwitchTax/searchTin/{tin}",
    "register":  "/Api/SwitchTax/RegisterTaxpayerAggregator",
    "taxpayers": "/Api/SwitchTax/GetAggregatorTaxPayers/{aggregator_id}",
    "transmit":  "/Api/SwitchTax/transmit/{irn}",
}

# Middleware document_type (UN/CEFACT) -> NRS invoice_type_code (same table as DigiTax)
DOCUMENT_TYPE_MAP = {"380": "381", "381": "380", "383": "384"}
TAX_CATEGORY = {"S": "STANDARD_VAT", "Z": "ZERO_VAT", "E": "EXEMPTED"}
NRS_TYPES = {"381": "Sales Invoice", "380": "Credit Note", "384": "Debit Note"}
BUSINESS_KINDS = {"B2B", "B2G"}
TOKEN_TTL_MARGIN = 120  # seconds before expiry to fetch a new token


class InterswitchError(Exception):
    """A lookup or setup call to Interswitch failed."""


@register_provider("interswitch")
class InterswitchProvider(AccessPointProvider):

    def __init__(self, credentials, base_url, production=False, company=None):
        super().__init__(credentials, base_url, production)
        self.company = company

    @classmethod
    def from_settings(cls, company=None) -> "InterswitchProvider":
        # An Interswitch client is an Aggregator acting for many taxpayers, so its
        # credentials are global. A client's own fields are used only when that
        # client is set to Interswitch and .env has none (firs_api_key may hold a DigiTax key).
        own = company is not None and str(getattr(company, "app_provider", "")).lower() == "interswitch"
        client_id = getattr(settings, "INTERSWITCH_CLIENT_ID", "") or (own and company.firs_api_key) or ""
        client_secret = getattr(settings, "INTERSWITCH_CLIENT_SECRET", "") or (own and company.firs_secret_key) or ""
        if not (client_id and client_secret):
            raise ProviderConfigError(
                "Interswitch ClientId / ClientSecret are not configured. Set INTERSWITCH_CLIENT_ID and "
                "INTERSWITCH_CLIENT_SECRET in .env (issued by Interswitch at onboarding)."
            )
        base_url = getattr(settings, "INTERSWITCH_BASE_URL", "")
        if not base_url:
            raise ProviderConfigError(
                "INTERSWITCH_BASE_URL is not configured. Interswitch's documentation leaves it as {baseUrl}; "
                "ask Interswitch for the sandbox base URL with your credentials."
            )
        return cls(credentials={"client_id": client_id, "client_secret": client_secret},
                   base_url=base_url, production=getattr(settings, "USE_FIRS_PRODUCTION", False),
                   company=company)

    # ── Auth ──────────────────────────────────────────────────

    def _token_key(self) -> str:
        return "interswitch:token:" + hashlib.sha256(self.credentials["client_id"].encode()).hexdigest()[:12]

    def _fetch_token(self) -> str:
        token = cache.get(self._token_key())
        if token:
            return token
        url = f"{self.base_url}{PATHS['token']}"
        try:
            resp = requests.post(url, json={"ClientId": self.credentials["client_id"],
                                            "ClientSecret": self.credentials["client_secret"]},
                                 headers={"Accept": "application/json"}, timeout=self.timeout)
        except requests.RequestException as exc:
            raise ProviderConfigError(f"Interswitch token request failed: {exc}")
        try:
            body = resp.json()
        except ValueError:
            body = {}
        token = body.get("Token") or body.get("token") or body.get("access_token")
        if resp.status_code not in (200, 201) or not token:
            raise ProviderConfigError(
                f"Interswitch token request failed: HTTP {resp.status_code} {self._extract_error(body) or resp.text[:300]}"
            )
        ttl = int(body.get("expires_in") or 3600)
        cache.set(self._token_key(), token, max(ttl - TOKEN_TTL_MARGIN, 60))
        return token

    def auth_headers(self) -> Dict[str, str]:
        return {"Authorization": f"Bearer {self._fetch_token()}"}

    def _call(self, method: str, path: str, **kwargs) -> Dict[str, Any]:
        """_request, plus: config errors as results, one re-auth on 401, and errors inside a 200 body."""
        for attempt in (1, 2):
            try:
                r = self._request(method, path, **kwargs)
            except ProviderConfigError as exc:
                return {"success": False, "status_code": None, "error": str(exc), "data": None}
            if r.get("status_code") == 401 and attempt == 1:
                cache.delete(self._token_key())
                continue
            break
        body = r.get("data")
        if r.get("success") and isinstance(body, dict):
            try:
                code = int(str(body.get("code") or body.get("errorCode") or 0))
            except ValueError:
                code = 0
            if code >= 400:
                r = {**r, "success": False, "status_code": code, "error": self._extract_error(body)}
        return r

    @staticmethod
    def _extract_error(data: Any) -> str:
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                parts = [err.get("details"), err.get("public_message")]
                text = " | ".join(str(p) for p in parts if p)
                if text:
                    return text
            for key in ("details", "errorMessage", "error_description", "message", "error"):
                if data.get(key):
                    return str(data[key])
        return str(data or "")

    # ── Identity: business_id and Service ID ─────────────────

    def _company_value(self, field: str, setting: str) -> str:
        value = str(getattr(self.company, field, "") or "").strip() if self.company is not None else ""
        return value or str(getattr(settings, setting, "") or "").strip()

    @property
    def service_id(self) -> str:
        return self._company_value("nrs_service_id", "INTERSWITCH_SERVICE_ID")

    def known_business_id(self, tin: str = "") -> str:
        value = self._company_value("nrs_business_id", "INTERSWITCH_BUSINESS_ID")
        return value or (cache.get(f"interswitch:business:{tin}") if tin else "") or ""

    def search_tin(self, tin: str) -> Dict[str, Any]:
        return self._call("GET", PATHS["search"].format(tin=tin))

    def resolve_business_id(self, tin: str) -> str:
        """NRS business UUID for the supplier: client record, .env, cache, or searchTin."""
        known = self.known_business_id(tin)
        if known:
            return known
        r = self.search_tin(tin)
        if not r.get("success"):
            raise InterswitchError(f"Could not look up business for TIN {tin}: {r.get('error')}")
        business_id = find_business_id(r.get("data"), tin)
        if not business_id:
            raise InterswitchError(
                f"Interswitch found TIN {tin} but no business id in the reply. Copy the business id from the "
                "NRS e-invoicing portal into the client's 'NRS business id'.")
        cache.set(f"interswitch:business:{tin}", business_id, 24 * 3600)
        return business_id

    # ── Aggregator onboarding ─────────────────────────────────

    @property
    def aggregator_id(self) -> str:
        return str(getattr(settings, "INTERSWITCH_AGGREGATOR_ID", "") or "").strip()

    def register_taxpayer(self, tin: str) -> Dict[str, Any]:
        if not self.aggregator_id:
            return {"success": False, "error": "INTERSWITCH_AGGREGATOR_ID is not configured"}
        return self._call("POST", PATHS["register"], json={"tin": tin, "AggregatorId": self.aggregator_id})

    def aggregator_taxpayers(self) -> Dict[str, Any]:
        if not self.aggregator_id:
            return {"success": False, "error": "INTERSWITCH_AGGREGATOR_ID is not configured"}
        return self._call("GET", PATHS["taxpayers"].format(aggregator_id=self.aggregator_id))

    # ── Payload ───────────────────────────────────────────────

    def build_irn(self, invoice_number: str, day) -> str:
        """InvoiceNo-ServiceId-YYYYMMDD. Separators other than the two hyphens are not allowed."""
        service_id = self.service_id
        if not service_id:
            raise ProviderConfigError(
                "NRS Service ID is not set. Put it on the client ('NRS service id') or INTERSWITCH_SERVICE_ID; "
                "it is shown on the NRS e-invoicing portal (the middle part of your IRNs).")
        number = re.sub(r"[^A-Za-z0-9]", "", str(invoice_number or ""))
        if not number:
            raise ProviderConfigError(f"Invoice number '{invoice_number}' has no letters or digits to build an IRN")
        suffix = f"-{service_id}-{day:%Y%m%d}"
        return number[: 50 - len(suffix)] + suffix

    def _supplier(self, mapped: Dict[str, Any]) -> Dict[str, Any]:
        co = self.company
        email = (getattr(co, "email", "") if co is not None else "") or getattr(settings, "INTERSWITCH_SUPPLIER_EMAIL", "")
        phone = (getattr(co, "phone", "") if co is not None else "") or getattr(settings, "INTERSWITCH_SUPPLIER_PHONE", "")
        address = " ".join(str(mapped.get("supplier_address") or "").split())
        return {
            "party_name": str(mapped.get("supplier_name") or "")[:100],
            "tin": str(mapped.get("supplier_tin") or "")[:20],
            "email": str(email or "")[:100],
            "telephone": normalise_phone(phone),
            "business_description": (getattr(settings, "INTERSWITCH_BUSINESS_DESCRIPTION", "") or None),
            "postal_address": {
                "street_name": address[:150],
                "city_name": str(mapped.get("supplier_city") or getattr(settings, "INTERSWITCH_SUPPLIER_CITY", "Lagos"))[:100],
                "postal_zone": str(mapped.get("supplier_postal") or "")[:20],
                "country": "NG",
            },
        }

    def _customer(self, mapped: Dict[str, Any]) -> Dict[str, Any]:
        email = mapped.get("buyer_email") or getattr(settings, "INTERSWITCH_CUSTOMER_FALLBACK_EMAIL", "")
        phone = mapped.get("buyer_phone") or getattr(settings, "INTERSWITCH_CUSTOMER_FALLBACK_PHONE", "")
        return {
            "party_name": str(mapped.get("buyer_name") or "")[:100],
            "tin": str(mapped.get("buyer_tin") or "").strip()[:20],
            "email": str(email or "")[:100],
            "telephone": normalise_phone(phone),
            "business_description": None,
            "postal_address": {
                "street_name": " ".join(str(mapped.get("buyer_address") or "").split())[:150],
                "city_name": str(mapped.get("buyer_city") or "Lagos")[:100],
                "postal_zone": str(mapped.get("buyer_postal") or "")[:20],
                "country": "NG",
            },
        }

    @staticmethod
    def _classification() -> Dict[str, str]:
        isic = str(getattr(settings, "INTERSWITCH_ISIC_CODE", "") or "").strip()
        if isic:
            return {"isic_code": isic,
                    "service_category": str(getattr(settings, "INTERSWITCH_SERVICE_CATEGORY", "") or "Services")}
        hsn = str(getattr(settings, "INTERSWITCH_HSN_CODE", "") or "").strip()
        if not hsn:
            raise ProviderConfigError(
                "Interswitch lines need a classification. Set INTERSWITCH_ISIC_CODE + INTERSWITCH_SERVICE_CATEGORY "
                "(services) or INTERSWITCH_HSN_CODE + INTERSWITCH_PRODUCT_CATEGORY (goods) in .env.")
        return {"hsn_code": hsn,
                "product_category": str(getattr(settings, "INTERSWITCH_PRODUCT_CATEGORY", "") or "Goods")}

    def _lines(self, mapped: Dict[str, Any]) -> List[Dict[str, Any]]:
        code_fields = self._classification()
        item_code = code_fields.get("isic_code") or code_fields.get("hsn_code")
        lines = []
        for line in mapped.get("lines") or []:
            net = money(line.get("line_net_amount") if line.get("line_net_amount") not in (None, "")
                        else Decimal(str(line.get("quantity") or 1)) * Decimal(str(line.get("unit_price") or 0)))
            if net <= 0:
                continue
            description = str(line.get("description") or "Item").strip() or "Item"
            qty = float(line.get("quantity") or 1)
            exact = exact_quantity_and_price(qty, net)
            if exact:
                qty, price = exact
            else:
                qty, price = 1.0, float(net)
            lines.append({
                **code_fields,
                "discount_rate": 0.0, "discount_amount": 0.0, "fee_rate": 0.0, "fee_amount": 0.0,
                "invoiced_quantity": qty,
                "line_extension_amount": float(net),
                "item": {
                    "name": description[:100],
                    "description": f"{float(line.get('quantity') or 1):g} x {description}"[:255],
                    "sellers_item_identification": item_code,
                },
                "price": {"price_amount": price, "base_quantity": 1,
                          "price_unit": str(line.get("unit_code") or "EA")},
                "_tax": (TAX_CATEGORY.get(str(line.get("tax_category") or "S"), "STANDARD_VAT"),
                         Decimal(str(line.get("vat_rate") if line.get("vat_rate") is not None else 7.5))),
            })
        return lines

    def build_payload(self, mapped: Dict[str, Any]) -> Dict[str, Any]:
        """Pure: no network. business_id comes from the client/.env/cache; submit() looks it up if missing."""
        now = timezone.localtime()
        today = now.date()  # NRS rejects back-dated invoices (seen with DigiTax); the source date is in Eagle
        kind = str(mapped.get("invoice_type") or "B2C").strip().upper()
        lines = self._lines(mapped)

        groups: "OrderedDict[tuple, Decimal]" = OrderedDict()
        for line in lines:
            category, rate = line.pop("_tax")
            groups[(category, rate)] = groups.get((category, rate), Decimal("0")) + Decimal(str(line["line_extension_amount"]))
        subtotals, tax_total, net_total = [], Decimal("0"), Decimal("0")
        for (category, rate), taxable in groups.items():
            tax = Decimal("0") if category == "EXEMPTED" else vat_on(taxable, rate)
            tax_total += tax
            net_total += taxable
            subtotals.append({"taxable_amount": float(taxable), "tax_amount": float(tax),
                              "tax_category": {"id": category, "percent": float(rate if category != "EXEMPTED" else 0)}})

        due = mapped.get("due_date")
        payload: Dict[str, Any] = {
            "business_id": self.known_business_id(str(mapped.get("supplier_tin") or "")),
            "irn": self.build_irn(mapped.get("invoice_number"), today),
            "invoice_kind": kind,
            "issue_date": today.isoformat(),
            "due_date": str(due)[:10] if due else today.isoformat(),
            "issue_time": now.strftime("%H:%M:%S"),
            "invoice_type_code": DOCUMENT_TYPE_MAP.get(str(mapped.get("document_type") or "380"), "381"),
            "payment_status": "PENDING",
            "tax_point_date": today.isoformat(),
            "document_currency_code": "NGN",
            "tax_currency_code": "NGN",
            "accounting_supplier_party": self._supplier(mapped),
            "invoice_line": lines,
            "tax_total": [{"tax_amount": float(tax_total), "tax_subtotal": subtotals}],
            "legal_monetary_total": {
                "line_extension_amount": float(net_total),
                "tax_exclusive_amount": float(net_total),
                "tax_inclusive_amount": float(net_total + tax_total),
                "payable_amount": float(net_total + tax_total),
            },
        }
        if str(mapped.get("buyer_tin") or "").strip():
            payload["accounting_customer_party"] = self._customer(mapped)
        if mapped.get("original_irn"):
            payload["billing_reference"] = [{
                "irn": str(mapped["original_irn"]),
                "issue_date": str(mapped.get("original_issue_date") or mapped.get("invoice_date") or today)[:10],
            }]
        return payload

    # ── Checks shared by submit() and the sandbox command ─────

    def offline_problems(self, payload: Dict[str, Any], mapped: Dict[str, Any]) -> List[str]:
        return payload_problems(payload) + ([self.total_mismatch(payload, mapped)] if self.total_mismatch(payload, mapped) else [])

    def payload_total(self, payload: Dict[str, Any]) -> Decimal:
        return money((payload.get("legal_monetary_total") or {}).get("payable_amount"))

    def total_mismatch(self, payload: Dict[str, Any], mapped: Dict[str, Any]) -> str:
        gross = mapped.get("gross_amount")
        if gross in (None, "") or self.payload_total(payload) == money(gross):
            return ""
        return (f"Interswitch would record {self.payload_total(payload):,.2f} but the invoice total is "
                f"{money(gross):,.2f}. Not sent.")

    def ensure_sandbox(self) -> None:
        super().ensure_sandbox()
        env = str(getattr(settings, "INTERSWITCH_ENVIRONMENT", "sandbox")).strip().lower()
        if env != "sandbox":
            raise ProviderConfigError(f"INTERSWITCH_ENVIRONMENT is '{env}'. Test submissions need 'sandbox'.")

    # ── Operations ────────────────────────────────────────────

    def normalise_status(self, raw_status: str) -> str:
        text = str(raw_status or "").lower()
        if "transmit" in text or "success" in text:
            return ProviderStatus.TRANSMITTED
        if "fail" in text or "error" in text or "reject" in text:
            return ProviderStatus.FAILED
        return ProviderStatus.UNKNOWN

    def submit(self, mapped: Dict[str, Any]) -> SubmissionResult:
        try:
            payload = self.build_payload(mapped)
            if not payload["business_id"]:
                payload["business_id"] = self.resolve_business_id(str(mapped.get("supplier_tin") or ""))
        except ProviderConfigError as exc:
            return self._fail(str(exc), "APP_CONFIG")
        except InterswitchError as exc:
            return self._fail(str(exc), "BUSINESS_ID")
        except Exception as exc:  # noqa: BLE001 — bad mapped data must not crash the pipeline
            return self._fail(f"Payload build failed: {exc!r}", "PAYLOAD_ERROR")

        problems = self.offline_problems(payload, mapped)
        if problems:
            code = "TOTAL_MISMATCH" if any("would record" in p for p in problems) else "PAYLOAD_INVALID"
            return self._fail("; ".join(problems), code, payload)

        r = self._call("POST", PATHS["invoice"], json=payload)
        if not r.get("success"):
            error = r.get("error") or ""
            code = "DUPLICATE_IRN" if "duplicate" in error.lower() else self._error_code(r)
            if code == "DUPLICATE_IRN":
                error += (f" (IRN {payload['irn']} was already used: Interswitch may already have this invoice, "
                          "or another invoice with the same number was sent today)")
            return SubmissionResult(success=False, provider=self.name, payload=payload, raw=r.get("data"),
                                    error=error, error_code=code, status_code=r.get("status_code"),
                                    duration_ms=r.get("duration_ms"), provider_status=ProviderStatus.FAILED)

        data = self._unwrap(r.get("data"))
        irn = data.get("IRN") or data.get("irn") or payload["irn"]
        return SubmissionResult(
            success=True, provider=self.name, payload=payload,
            irn=irn, qr_code=data.get("QRCodeData") or data.get("qr_code") or "",
            provider_invoice_id=irn, provider_status=ProviderStatus.TRANSMITTED,
            raw=r.get("data"), status_code=r.get("status_code"), duration_ms=r.get("duration_ms"),
        )

    def _fail(self, error: str, code: str, payload: Optional[Dict[str, Any]] = None) -> SubmissionResult:
        return SubmissionResult(success=False, provider=self.name, payload=payload or {}, error=error,
                                error_code=code, provider_status=ProviderStatus.FAILED)

    def get_status(self, provider_invoice_id: str) -> SubmissionResult:
        # Interswitch has no status endpoint: postInvoice's answer is final, and a
        # successful submission is stored as TRANSMITTED, so this is never polled.
        return SubmissionResult(success=False, provider=self.name, provider_invoice_id=provider_invoice_id,
                                error="Interswitch has no invoice status endpoint")

    def validate_tin(self, tin: str) -> Dict[str, Any]:
        # searchTin only finds businesses onboarded to NRS e-invoicing; a buyer that is
        # not onboarded still has a valid TIN, so it must not be stripped from the invoice.
        return {"success": True, "supported": False, "tin": tin}

    def health_check(self) -> Dict[str, Any]:
        try:
            self._fetch_token()
        except ProviderConfigError as exc:
            return {"success": False, "provider": self.name, "base_url": self.base_url, "detail": str(exc)}
        return {"success": True, "provider": self.name, "base_url": self.base_url, "detail": "token issued"}


# ── helpers ───────────────────────────────────────────────────

def normalise_phone(phone) -> str:
    """'0803 123 4567' -> '+2348031234567' (max 20)."""
    digits = re.sub(r"[^\d+]", "", str(phone or ""))
    if digits.startswith("0") and len(digits) == 11:
        digits = "+234" + digits[1:]
    elif digits.startswith("234"):
        digits = "+" + digits
    return digits[:20]


def find_business_id(data: Any, tin: str) -> str:
    """Find the business record for `tin` anywhere in a searchTin reply and return its id."""
    wanted = re.sub(r"\W", "", str(tin)).upper()

    def walk(node):
        if isinstance(node, dict):
            tins = [v for k, v in node.items() if "tin" in k.lower() and isinstance(v, str)]
            if any(re.sub(r"\W", "", t).upper() == wanted for t in tins):
                for key in ("business_id", "businessId", "BusinessId", "id"):
                    if node.get(key):
                        return str(node[key])
            for value in node.values():
                found = walk(value)
                if found:
                    return found
        elif isinstance(node, list):
            for value in node:
                found = walk(value)
                if found:
                    return found
        return ""

    return walk(data)


def payload_problems(payload: Dict[str, Any]) -> List[str]:
    """Offline checks against the Interswitch postInvoice schema."""
    problems = []
    for field in ("business_id", "irn", "invoice_kind", "issue_date", "due_date", "issue_time",
                  "invoice_type_code", "tax_point_date", "document_currency_code", "tax_currency_code"):
        if not payload.get(field):
            problems.append(f"missing {field}")
    if payload.get("business_id") and not re.fullmatch(r"[0-9a-fA-F-]{36}", str(payload["business_id"])):
        problems.append(f"business_id '{payload['business_id']}' is not a 36-character UUID")
    if len(str(payload.get("irn", ""))) > 50:
        problems.append("irn is longer than 50 characters")
    if payload.get("invoice_type_code") not in NRS_TYPES:
        problems.append(f"invoice_type_code {payload.get('invoice_type_code')} is not 381, 380 or 384")
    if payload.get("invoice_type_code") in ("380", "384") and not payload.get("billing_reference"):
        problems.append("credit/debit note needs billing_reference (the original invoice's IRN); Sage does not give it")

    for role in ("accounting_supplier_party", "accounting_customer_party"):
        party = payload.get(role)
        if party is None:
            if role == "accounting_supplier_party" or payload.get("invoice_kind") in BUSINESS_KINDS:
                problems.append(f"missing {role}")
            continue
        who = "supplier" if "supplier" in role else "customer"
        for field in ("party_name", "tin", "email", "telephone"):
            if not party.get(field):
                problems.append(f"{who} {field} is required" + (
                    " (client phone in admin, or INTERSWITCH_SUPPLIER_PHONE)" if (who, field) == ("supplier", "telephone") else
                    " (Sage customer, or INTERSWITCH_CUSTOMER_FALLBACK_*)" if who == "customer" and field in ("email", "telephone") else ""))
        if who == "customer" and party.get("tin") and len(party["tin"]) < 5:
            problems.append("customer tin must be at least 5 characters")
        address = party.get("postal_address") or {}
        if who == "supplier" and not address.get("street_name"):
            problems.append("supplier street_name is required (client address)")

    if not payload.get("invoice_line"):
        problems.append("invoice has no lines with an amount")
    for i, line in enumerate(payload.get("invoice_line") or [], start=1):
        if not (line.get("hsn_code") or line.get("isic_code")):
            problems.append(f"line {i}: no hsn_code / isic_code")
        if money(Decimal(str(line["invoiced_quantity"])) * Decimal(str(line["price"]["price_amount"]))) \
                != money(line["line_extension_amount"]):
            problems.append(f"line {i}: quantity x price != line_extension_amount")

    total = payload.get("legal_monetary_total") or {}
    tax = sum((Decimal(str(t["tax_amount"])) for t in payload.get("tax_total") or []), Decimal("0"))
    if money(total.get("tax_inclusive_amount")) != money(total.get("tax_exclusive_amount")) + money(tax):
        problems.append("tax_inclusive_amount != tax_exclusive_amount + tax")
    return problems
