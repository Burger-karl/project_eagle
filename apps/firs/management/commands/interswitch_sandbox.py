"""
Test Sage 200 and Excel invoices end to end against the Interswitch (SwitchTax) SANDBOX.

    python manage.py interswitch_sandbox check --client "Link"        # token, taxpayer registration, identity
    python manage.py interswitch_sandbox taxpayers                    # taxpayers under your Aggregator
    python manage.py interswitch_sandbox register --client "Link"     # register the client's TIN (once)
    python manage.py interswitch_sandbox search-tin --tin 04702493-0001
    python manage.py interswitch_sandbox sage200 --client "Link" --sage-id 40079            # dry run
    python manage.py interswitch_sandbox sage200 --client "Link" --sage-id 40079 --submit --tag T1
    python manage.py interswitch_sandbox excel "C:/invoices/September.xls" --client "Link" --submit

Runner shared with digitax_sandbox: see apps/firs/management/sandbox.py.
Interswitch rejects a repeated IRN, and the IRN is built from the invoice number and
today's date: use --tag to send the same invoice again on the same day.

Sandbox vs production is a per-taxpayer state at Interswitch (MoveToProduction),
not a different key, so --submit refuses unless INTERSWITCH_ENVIRONMENT=sandbox and
FIRS_USE_PRODUCTION is off. This command never calls MoveToProduction.
"""
import json

from django.conf import settings
from django.core.management.base import CommandError

from apps.firs.management.sandbox import SandboxCommand
from apps.firs.providers.interswitch import NRS_TYPES, InterswitchError, find_business_id


class Command(SandboxCommand):
    help = "Send Sage 200 or Excel invoices to the Interswitch sandbox (dry run unless --submit). Saves nothing."
    provider_name = "interswitch"
    title = "Interswitch"
    extra_actions = ("taxpayers", "register", "search-tin")
    actions_needing_client = ("register",)

    def add_provider_arguments(self, parser):
        parser.add_argument("--tin", help="search-tin: the TIN to look up.")

    def header(self):
        p = self.provider
        self.stdout.write(f"  Client  id {p.credentials['client_id'][:6]}...   Aggregator {p.aggregator_id or '(not set)'}"
                          f"   environment {getattr(settings, 'INTERSWITCH_ENVIRONMENT', 'sandbox')}")

    def describe(self, payload, mapped):
        code, kind = payload["invoice_type_code"], payload["invoice_kind"]
        customer = payload.get("accounting_customer_party")
        buyer = (f"{customer['party_name']}  TIN {customer['tin']}  email {customer['email'] or '-'}  "
                 f"phone {customer['telephone'] or '-'}") if customer else f"{mapped.get('buyer_name')} (consumer, no TIN)"
        return {
            "number": f"{mapped.get('invoice_number')}   IRN {payload['irn']}",
            "type": f"{kind}, NRS {code} {NRS_TYPES.get(code, '(unknown code)')}",
            "buyer": buyer,
            "lines": len(payload["invoice_line"]),
        }

    # ------------------------------------------------------------------
    def action_check(self):
        out, p, problems = self.stdout.write, self.provider, 0
        health = p.health_check()
        if not health["success"]:
            raise CommandError(f"Interswitch did not issue a token: {health['detail']}")
        out(self.style.SUCCESS("  Token issued: ClientId and ClientSecret are accepted."))

        if not p.aggregator_id:
            out(self.style.WARNING("  INTERSWITCH_AGGREGATOR_ID is blank: taxpayers cannot be registered or listed."))
        else:
            r = p.aggregator_taxpayers()
            if r["success"]:
                out(f"  Taxpayers under Aggregator {p.aggregator_id}: {json.dumps(r.get('data'), default=str)[:600]}")
            else:
                out(self.style.ERROR(f"  Could not list taxpayers: {r.get('error')}"))
                problems += 1

        if self.company is None:
            out("  Add --client to check a client's NRS identity and supplier details.")
        else:
            problems += self._check_client()

        for name in ("INTERSWITCH_ISIC_CODE", "INTERSWITCH_HSN_CODE"):
            if getattr(settings, name, ""):
                out(f"  Line classification  {name}={getattr(settings, name)}")
                break
        else:
            out(self.style.ERROR("  No line classification: set INTERSWITCH_ISIC_CODE + INTERSWITCH_SERVICE_CATEGORY "
                                 "(services) or INTERSWITCH_HSN_CODE + INTERSWITCH_PRODUCT_CATEGORY (goods)."))
            problems += 1
        if not (getattr(settings, "INTERSWITCH_CUSTOMER_FALLBACK_EMAIL", "") and
                getattr(settings, "INTERSWITCH_CUSTOMER_FALLBACK_PHONE", "")):
            out(self.style.WARNING("  INTERSWITCH_CUSTOMER_FALLBACK_EMAIL / _PHONE not both set: a B2B buyer without "
                                   "an email or phone in Sage (or any Excel buyer) cannot be sent."))
        if problems:
            raise CommandError(f"{problems} configuration problem(s).")
        out(self.style.SUCCESS("  Ready for sandbox tests."))

    def _check_client(self) -> int:
        out, p, co, problems = self.stdout.write, self.provider, self.company, 0
        if p.service_id:
            out(f"  NRS Service ID   {p.service_id}   (IRN e.g. {p.build_irn('INV001', __import__('datetime').date.today())})")
        else:
            out(self.style.ERROR("  NRS Service ID not set (client 'NRS service id' or INTERSWITCH_SERVICE_ID)."))
            problems += 1
        try:
            out(f"  NRS business id  {p.resolve_business_id(co.tin)}")
        except InterswitchError as exc:
            out(self.style.ERROR(f"  NRS business id  {exc}"))
            problems += 1
        if not (co.phone or getattr(settings, "INTERSWITCH_SUPPLIER_PHONE", "")):
            out(self.style.ERROR("  Supplier telephone is required: fill Phone on the client in the admin."))
            problems += 1
        if not co.email:
            out(self.style.ERROR("  Supplier email is required: fill Email on the client in the admin."))
            problems += 1
        return problems

    def action_taxpayers(self):
        r = self.provider.aggregator_taxpayers()
        if not r["success"]:
            raise CommandError(f"Could not list taxpayers: {r.get('error')}")
        self.stdout.write(json.dumps(r.get("data"), indent=2, default=str))

    def action_register(self):
        r = self.provider.register_taxpayer(self.company.tin)
        if not r["success"]:
            raise CommandError(f"Interswitch refused to register {self.company.tin}: {r.get('error')}")
        self.stdout.write(self.style.SUCCESS(f"  Registered {self.company.name} ({self.company.tin}) under "
                                             f"Aggregator {self.provider.aggregator_id}."))
        self.stdout.write(f"  {json.dumps(r.get('data'), default=str)[:600]}")

    def action_search_tin(self):
        tin = self.opts["tin"] or (self.company.tin if self.company else "")
        if not tin:
            raise CommandError("search-tin needs --tin (or --client).")
        r = self.provider.search_tin(tin)
        if not r["success"]:
            raise CommandError(f"Not found / error for {tin}: {r.get('error')}")
        self.stdout.write(json.dumps(r.get("data"), indent=2, default=str)[:4000])
        business_id = find_business_id(r.get("data"), tin)
        self.stdout.write(self.style.SUCCESS(f"\n  business id for {tin}: {business_id or '(not found in the reply)'}"))
