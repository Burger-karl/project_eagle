"""
Test Sage 200 and Excel invoices end to end against the DigiTax SANDBOX.

    python manage.py digitax_sandbox check
    python manage.py digitax_sandbox items                                       # your DigiTax items and ids
    python manage.py digitax_sandbox create-item --category ZERO_VAT              # item for zero-rated lines
    python manage.py digitax_sandbox sage200 --client "Link"                      # dry run, oldest invoice
    python manage.py digitax_sandbox sage200 --client "Link" --sage-id 12345 --submit
    python manage.py digitax_sandbox excel "C:/invoices/September.xls" --client "Link" --submit --tag T1

Runner shared with interswitch_sandbox: see apps/firs/management/sandbox.py.
--submit refuses unless the DigiTax key is a sandbox key (starts NGA_TEST) and
FIRS_USE_PRODUCTION is off. Nothing is saved in Eagle or written back to Sage.
"""

from django.conf import settings
from django.core.management.base import CommandError

from apps.firs.management.sandbox import SandboxCommand
from apps.firs.providers.digitax import BUSINESS_KINDS
from apps.firs.providers.digitax_checks import NRS_INVOICE_TYPES


class Command(SandboxCommand):
    help = "Send Sage 200 or Excel invoices to the DigiTax sandbox (dry run unless --submit). Saves nothing."
    provider_name = "digitax"
    title = "DigiTax"
    extra_actions = ("items", "create-item")

    def add_provider_arguments(self, parser):
        parser.add_argument("--category", choices=["ZERO_VAT", "EXEMPTED", "STANDARD_VAT"],
                            help="create-item: the VAT category of the new item.")

    def header(self):
        key = self.provider.credentials.get("api_key", "")
        env = "SANDBOX" if self.provider.is_sandbox_key else "LIVE (not a sandbox key)"
        self.stdout.write(f"  Key     {key[:8]}... -> {env}")

    def describe(self, payload, mapped):
        code, kind = payload["invoice_type_code"], payload["invoice_kind"]
        buyer_tin = str(mapped.get("buyer_tin") or "").strip()
        party = payload.get("party_id") or ("found/created from TIN at submit"
                                            if kind in BUSINESS_KINDS and buyer_tin else "none")
        return {
            "number": payload["trader_invoice_number"],
            "type": f"{kind}, NRS {code} {NRS_INVOICE_TYPES.get(code, '(unknown code)')}",
            "buyer": f"{mapped.get('buyer_name')}  TIN {buyer_tin or '-'}  party {party}",
            "lines": len(payload["items"]),
        }

    # ------------------------------------------------------------------
    def action_check(self):
        out, p = self.stdout.write, self.provider
        health = p.health_check()
        if not health["success"]:
            raise CommandError(f"DigiTax did not accept the key: {health['detail']}")
        out(self.style.SUCCESS("  Key accepted by DigiTax."))

        items = {"STANDARD_VAT": settings.DIGITAX_ITEM_ID}
        items.update({k: v for k, v in (settings.DIGITAX_ITEM_IDS or {}).items() if v})
        problems = 0
        for category, item_id in items.items():
            r = p._request("GET", f"/items/{item_id}")
            if not r["success"]:
                out(self.style.ERROR(f"  Item {item_id} for {category}: not found ({r.get('error')})"))
                problems += 1
                continue
            item = p._unwrap(r["data"])
            note = "" if item.get("tax_category_code") == category else \
                self.style.WARNING(f"  <- item is {item.get('tax_category_code')}, used for {category} lines")
            out(f"  Item for {category:<12} {item_id}  '{item.get('item_name')}'{note}")
        for category in ("ZERO_VAT", "EXEMPTED"):
            if not (settings.DIGITAX_ITEM_IDS or {}).get(category):
                out(self.style.WARNING(
                    f"  No item for {category} lines: DigiTax rejects them on the STANDARD_VAT item "
                    f"('tax rate does not match item tax category'). Fix: "
                    f"manage.py digitax_sandbox create-item --category {category}"))

        party = getattr(settings, "FIRS_DIGITAX_PARTY_ID", "")
        if party:
            r = p._request("GET", f"/parties/{party}")
            label = p._unwrap(r.get("data")).get("name") if r["success"] else f"NOT FOUND ({r.get('error')})"
            out(f"  Default B2C party  {party}  {label}")
            problems += 0 if r["success"] else 1
        if not getattr(settings, "DIGITAX_PARTY_FALLBACK_EMAIL", ""):
            out(self.style.WARNING("  DIGITAX_PARTY_FALLBACK_EMAIL is blank: a B2B buyer that is not yet a "
                                   "DigiTax party cannot be created (DigiTax requires an email)."))
        if problems:
            raise CommandError(f"{problems} configuration problem(s).")
        out(self.style.SUCCESS("  Ready for sandbox tests."))

    # ------------------------------------------------------------------
    def action_items(self):
        p, after = self.provider, None
        self.stdout.write(f"\n  {'id':<34} {'tax category':<14} name")
        while True:
            r = p._request("GET", "/items", params={"page_size": 20, **({"after": after} if after else {})})
            if not r["success"]:
                raise CommandError(f"Could not list items: {r.get('error')}")
            for item in r["data"].get("data") or []:
                self.stdout.write(f"  {item['id']:<34} {item.get('tax_category_code', ''):<14} {item.get('item_name')}")
            after = (r["data"].get("cursor") or {}).get("next")
            if not after:
                break

    def action_create_item(self):
        self.guard()
        category = self.opts["category"]
        if not category:
            raise CommandError("create-item needs --category ZERO_VAT, EXEMPTED or STANDARD_VAT.")
        p = self.provider
        base = p._request("GET", f"/items/{settings.DIGITAX_ITEM_ID}")
        if not base["success"]:
            raise CommandError(f"Could not read your standard item {settings.DIGITAX_ITEM_ID} to copy: {base.get('error')}")
        src = p._unwrap(base["data"])
        label = {"ZERO_VAT": "Zero VAT", "EXEMPTED": "VAT exempt", "STANDARD_VAT": "Standard VAT"}[category]
        body = {
            "tax_category_code": category,
            "item_name":        f"{src.get('item_name') or 'Services'} ({label})"[:100],
            "description":      src.get("description") or src.get("item_name") or "Services",
            "product_category": src.get("product_category") or "Software and Technology Products",
            "hsn_code":         src.get("hsn_code") or "2847.00",
            "is_service":       bool(src.get("is_service")),
        }
        r = p._request("POST", "/items", json=body)
        if not r["success"]:
            raise CommandError(f"DigiTax refused the item: {r.get('error')}")
        item_id = p._unwrap(r["data"]).get("id")
        env = {"ZERO_VAT": "DIGITAX_ITEM_ID_ZERO_RATED", "EXEMPTED": "DIGITAX_ITEM_ID_EXEMPT",
               "STANDARD_VAT": "DIGITAX_ITEM_ID_STANDARD"}[category]
        self.stdout.write(self.style.SUCCESS(f"\n  Created {category} item {item_id}  '{body['item_name']}'"))
        self.stdout.write(f"  Add to .env, then restart the server/worker:\n\n    {env}={item_id}\n")
