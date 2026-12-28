"""
Shared runner for the APP sandbox commands (digitax_sandbox, interswitch_sandbox).

Each Sage 200 row or Excel invoice goes through the same mapper and the same
provider adapter the live pipelines use. Without --submit nothing leaves the
machine: the command shows the payload summary and every offline problem. With
--submit it sends it, follows the status until it is final, and reports the IRN.

Nothing is saved in Eagle, nothing is written back to Sage, and --submit refuses
unless provider.ensure_sandbox() agrees the call lands in a sandbox.

A subclass sets `provider_name`, `title`, `extra_actions`, and implements
`describe()` plus one `action_<name>()` method per extra action.
"""

import json
import time
from decimal import Decimal
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.core.models import ClientCompany
from apps.firs.providers import ProviderConfigError, ProviderStatus, get_provider

FINAL = {ProviderStatus.SIGNED, ProviderStatus.TRANSMITTED, ProviderStatus.FAILED}


class SandboxCommand(BaseCommand):
    provider_name = ""
    title = ""
    extra_actions: tuple = ()
    actions_needing_client: tuple = ()

    def add_arguments(self, parser):
        parser.add_argument("source", choices=["check", *self.extra_actions, "sage200", "excel"])
        parser.add_argument("path", nargs="?", help="Invoice file for 'excel' (.xls, .xlsx or .csv)")
        parser.add_argument("--client", help="Client name (or part). Required when several clients are active.")
        parser.add_argument("--submit", action="store_true", help="Actually send to the sandbox.")
        parser.add_argument("--limit", type=int,
                            help="How many invoices (sage200 default 1, excel default all in the file).")
        parser.add_argument("--sage-id", help="sage200: one Sage record (PostAR AutoIdx).")
        parser.add_argument("--after", type=int, help="sage200: start after this Sage record number.")
        parser.add_argument("--invoice", help="Only the invoice with this number.")
        parser.add_argument("--tag", default="",
                            help="Append '-TAG' to invoice numbers, to resend the same invoice as a new test.")
        parser.add_argument("--wait", type=int, default=30, help="Seconds to wait for a final status (default 30).")
        parser.add_argument("--show-payload", action="store_true", help="Print the full JSON payload.")
        self.add_provider_arguments(parser)

    def add_provider_arguments(self, parser):
        pass

    # ------------------------------------------------------------------
    def handle(self, *args, **opts):
        self.opts = opts
        source = opts["source"]
        self.company = self._company(opts["client"], required=source in ("sage200", "excel", *self.actions_needing_client))
        try:
            self.provider = get_provider(self.company, name=self.provider_name)
        except ProviderConfigError as exc:
            raise CommandError(str(exc))
        self.stdout.write(self.style.MIGRATE_HEADING(self.title))
        self.stdout.write(f"  URL     {self.provider.base_url}")
        self.header()
        if self.company is not None:
            self.stdout.write(f"  Client  {self.company.name} ({self.company.tin})")

        if source == "check":
            return self.action_check()
        if source in self.extra_actions:
            return getattr(self, "action_" + source.replace("-", "_"))()

        if opts["submit"]:
            self.guard()
        invoices = self._sage200() if source == "sage200" else self._excel()
        if not invoices:
            raise CommandError("No invoices to test.")
        outcomes = [self._run(label, mapped) for label, mapped in invoices]
        ok, bad = outcomes.count(True), outcomes.count(False)
        self.stdout.write("")
        style = self.style.SUCCESS if not bad else self.style.ERROR
        verb = "accepted by NRS" if opts["submit"] else "would be accepted (offline checks)"
        self.stdout.write(style(f"{ok} of {len(outcomes)} invoice(s) {verb}; {bad} with problems."))
        self.stdout.write("Nothing was saved in Eagle and nothing was written back to Sage.")
        if bad:
            raise CommandError(f"{bad} invoice(s) failed. See above.")

    def header(self):
        pass

    def action_check(self):
        raise NotImplementedError

    def describe(self, payload, mapped) -> dict:
        """{'number', 'type', 'buyer', 'lines'} for the summary line of one invoice."""
        raise NotImplementedError

    def guard(self):
        try:
            self.provider.ensure_sandbox()
        except ProviderConfigError as exc:
            raise CommandError(f"Refusing to submit: {exc}")

    # ------------------------------------------------------------------
    def _company(self, name_part, required):
        qs = ClientCompany.objects.filter(is_active=True).order_by("name")
        if name_part:
            qs = qs.filter(name__icontains=name_part)
        if qs.count() == 1:
            return qs.first()
        if not required and not name_part:
            return None
        if not qs.exists():
            raise CommandError("No active client matches. Add one in the admin (Core > Client companies).")
        raise CommandError("Several active clients match; narrow it with --client: " + ", ".join(c.name for c in qs))

    def _sage200(self):
        from apps.sage200.field_mapper import MappingError, Sage200FieldMapper
        from apps.sage200.odbc_client import Sage200ConnectionError, Sage200ODBCClient, is_not_an_invoice

        company, o = self.company, self.opts
        odbc = Sage200ODBCClient(company)
        try:
            if o["sage_id"]:
                raw = odbc.get_invoice_by_id(o["sage_id"])
                if not raw:
                    raise CommandError(f"No Sage record {o['sage_id']}.")
                raws = [raw]
            else:
                fetch = 500 if o["invoice"] else (o["limit"] or 1)
                raws = odbc.get_new_invoices(limit=fetch, after_id=o["after"])
        except Sage200ConnectionError as exc:
            raise CommandError(f"Cannot read Sage 200: {exc}")
        if o["invoice"]:
            raws = [r for r in raws if str(r.get("invoice_number", "")).strip() == o["invoice"]]
        raws = raws[: o["limit"] or (len(raws) if o["invoice"] or o["sage_id"] else 1)]

        invoices = []
        for raw in raws:
            code = str(raw.get("tr_type_code") or "").strip()
            label = f"Sage #{raw.get('invoice_id')} {code}".strip()
            if is_not_an_invoice(raw):
                self.stdout.write(self.style.ERROR(
                    f"\n{label} {raw.get('invoice_number')}: Sage code {code} is a cash receipt, not an "
                    "invoice. Skipped (the pull skips these too)."))
                continue
            try:
                invoices.append((label, Sage200FieldMapper(company, raw).map()))
            except MappingError as exc:
                self.stdout.write(self.style.ERROR(f"\n{label} {raw.get('invoice_number')}: cannot map: {exc}"))
        return invoices

    def _excel(self):
        from apps.excel_intake.excel_field_mapper import ExcelFieldMapper, MappingError
        from apps.excel_intake.excel_parser import ExcelParseError
        from apps.excel_intake.parsing import get_parser

        if not self.opts["path"]:
            raise CommandError("excel needs the file path.")
        path = Path(self.opts["path"])
        if not path.is_file():
            raise CommandError(f"File not found: {path}")
        try:
            result = get_parser(path.read_bytes(), path.name, client=self.company).parse()
        except ExcelParseError as exc:
            raise CommandError(f"Could not read {path.name}: {exc}")
        for err in result.errors:
            where = err.get("data", {}).get("sheet") or f"row {err['row']}"
            self.stdout.write(self.style.WARNING(f"  Skipped {where}: {'; '.join(err.get('errors', []))}"))

        rows = result.invoices
        if self.opts["invoice"]:
            rows = [r for r in rows if str(r.get("invoice_number", "")).strip() == self.opts["invoice"]]
        if self.opts["limit"]:
            rows = rows[: self.opts["limit"]]

        invoices = []
        for row in rows:
            label = f"{path.name} {'sheet' if row.get('source_sheet') else 'row'} {row.get('row_number')}"
            try:
                invoices.append((label, ExcelFieldMapper(self.company, row).map()))
            except MappingError as exc:
                self.stdout.write(self.style.ERROR(f"\n{label}: cannot map: {exc}"))
        return invoices

    # ------------------------------------------------------------------
    def _run(self, label, mapped) -> bool:
        out, p, o = self.stdout.write, self.provider, self.opts
        if o["tag"]:
            mapped = dict(mapped, invoice_number=f"{mapped['invoice_number']}-{o['tag']}"[-30:])
        try:
            payload = p.build_payload(mapped)
        except ProviderConfigError as exc:
            out(self.style.ERROR(f"\n{label}: {exc}"))
            return False

        info = self.describe(payload, mapped)
        gross = Decimal(str(mapped.get("gross_amount") or 0))
        total = p.payload_total(payload)
        out(self.style.MIGRATE_LABEL(f"\n{label}   Invoice {info['number']}"))
        out(f"  Type     {info['type']}")
        out(f"  Buyer    {info['buyer']}")
        out(f"  Lines    {info['lines']}   Invoice total {gross:,.2f}   "
            f"{self.title} will record {total:,.2f}" if total is not None else f"  Lines    {info['lines']}")
        if o["show_payload"]:
            out(json.dumps(payload, indent=2, default=str))

        from apps.compliance.checks import check_invoice
        si_problems, si_warnings = check_invoice(mapped)
        for x in si_warnings:
            out(self.style.WARNING(f"  WARNING  {x}"))
        problems = si_problems + p.offline_problems(payload, mapped)
        for x in problems:
            out(self.style.ERROR(f"  PROBLEM  {x}"))
        if problems or not o["submit"]:
            return not problems

        result = p.submit(mapped)
        if not result.success:
            out(self.style.ERROR(f"  REJECTED [{result.error_code}] {result.error}"))
            if result.raw:
                out(f"  {self.title} said: {json.dumps(result.raw, default=str)[:800]}")
            return False
        out(f"  Sent     id {result.provider_invoice_id}  IRN {result.irn}  status {result.provider_status}")

        status, deadline = result, time.monotonic() + o["wait"]
        while status.provider_status not in FINAL and time.monotonic() < deadline:
            time.sleep(3)
            status = p.get_status(result.provider_invoice_id)
            if not status.success:
                out(self.style.WARNING(f"  Status check failed: {status.error}"))
                break
        raw = status.raw if isinstance(status.raw, dict) else {}
        if status.provider_status == ProviderStatus.FAILED:
            out(self.style.ERROR(f"  NRS REJECTED  {json.dumps(raw, default=str)[:800]}"))
            return False
        if status.provider_status not in FINAL:
            out(self.style.WARNING(f"  Still {status.provider_status} after {o['wait']}s. Check later with: manage.py "
                                   f"app_provider status --provider {self.provider_name} --id {result.provider_invoice_id}"))
            return False
        recorded = raw.get("payable_amount", total)
        out(self.style.SUCCESS(f"  ACCEPTED IRN {status.irn or result.irn}   recorded payable {recorded}"))
        return True
