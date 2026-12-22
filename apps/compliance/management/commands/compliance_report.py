"""
Write the compliance report (every invoice handed to an APP) as CSV.

    manage.py compliance_report --from 2026-11-01 --to 2026-11-30 --out nov.csv [--client <id>]
"""

from datetime import datetime
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from apps.compliance import reports


def _date(value):
    try:
        return datetime.strptime(value, "%Y-%m-%d").date() if value else None
    except ValueError:
        raise CommandError(f"'{value}' is not a YYYY-MM-DD date")


class Command(BaseCommand):
    help = "Export the System Integrator compliance report as CSV"

    def add_arguments(self, parser):
        parser.add_argument("--from", dest="start")
        parser.add_argument("--to", dest="end")
        parser.add_argument("--client")
        parser.add_argument("--out", required=True)

    def handle(self, start=None, end=None, client=None, out=None, **options):
        data = reports.rows(_date(start), _date(end), client)
        Path(out).write_text(reports.to_csv(data, reports.header()), encoding="utf-8")
        failed = sum(1 for r in data if r["audit_check"] != "ok")
        self.stdout.write(self.style.SUCCESS(f"{len(data)} record(s) written to {out}")
                          + (self.style.ERROR(f"  {failed} failed the audit check") if failed else ""))
