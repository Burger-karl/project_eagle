"""
Cancel Sage 200 customer receipts that were pulled into Eagle as invoices.

Older pulls read every credit row in PostAR as a credit note, including cash book
receipts (code CBAR). Those are not tax invoices and must never go to FIRS. The
pull now skips them; this cleans up the ones already in Eagle so retries stop.

    python manage.py cancel_sage_receipts            # show what would change
    python manage.py cancel_sage_receipts --apply    # cancel them

Invoices that already have an IRN are only listed, never changed.
"""
from django.core.management.base import BaseCommand, CommandError

from apps.core.models import ClientCompany
from apps.invoices.models import Invoice, InvoiceStatus
from apps.sage200.odbc_client import Sage200ConnectionError, Sage200ODBCClient, excluded_record_ids


class Command(BaseCommand):
    help = "Cancel Sage 200 receipts (not tax invoices) that earlier pulls saved as invoices."

    def add_arguments(self, parser):
        parser.add_argument("--client", help="Only clients whose name contains this text.")
        parser.add_argument("--apply", action="store_true", help="Make the change (default: preview only).")

    def handle(self, *args, **opts):
        clients = ClientCompany.objects.filter(is_active=True)
        if opts["client"]:
            clients = clients.filter(name__icontains=opts["client"])
        if not clients.exists():
            raise CommandError("No active client matches.")

        for company in clients:
            client = Sage200ODBCClient(company)
            try:
                ids = excluded_record_ids(client)
            except Sage200ConnectionError as exc:
                self.stderr.write(self.style.ERROR(f"{company.name}: cannot read Sage 200: {exc}"))
                continue
            found = Invoice.objects.filter(client=company, source_system="SAGE200", sage_invoice_id__in=ids)
            with_irn = found.exclude(irn="")
            to_cancel = found.filter(irn="").exclude(status=InvoiceStatus.CANCELLED)

            self.stdout.write(self.style.MIGRATE_HEADING(f"\n{company.name}"))
            self.stdout.write(f"  Sage rows with codes {', '.join(client.excluded_tr_types())}: {len(ids)}")
            self.stdout.write(f"  In Eagle as invoices: {found.count()}   to cancel: {to_cancel.count()}")
            for inv in with_irn:
                self.stdout.write(self.style.WARNING(
                    f"  Has an IRN, left as is: Sage #{inv.sage_invoice_id} {inv.sage_invoice_number} "
                    f"{inv.gross_amount:,.2f} IRN {inv.irn}"))
            if opts["apply"] and to_cancel.exists():
                n = to_cancel.update(
                    status=InvoiceStatus.CANCELLED, error_code="NOT_AN_INVOICE", next_retry_at=None,
                    error_message="Sage cash book receipt/refund, not a tax invoice. Not sent to FIRS.")
                self.stdout.write(self.style.SUCCESS(f"  Cancelled {n}."))

        if not opts["apply"]:
            self.stdout.write("\nPreview only. Run again with --apply to cancel them.")
