"""
Verify the audit trail: hashes, chain links and ECDSA signatures of every
TransmissionRecord. Exit code 1 if anything fails.

    manage.py verify_audit            # every chain, every record
    manage.py verify_audit --last 500 # only the newest 500 records per chain

Write the printed head hashes down outside Eagle (e.g. in the monthly report):
a later run that shows an earlier head means records were removed from the end.
"""

import sys

from django.core.management.base import BaseCommand

from apps.compliance import audit
from apps.core.models import ClientCompany


class Command(BaseCommand):
    help = "Check that no audit record was changed, removed or inserted"

    def add_arguments(self, parser):
        parser.add_argument("--last", type=int, default=None)

    def handle(self, last=None, **options):
        results = audit.verify_all(limit=last)
        if not results:
            self.stdout.write("No audit records yet.")
            return
        names = {str(c.pk): c.name for c in ClientCompany.objects.all()}
        failed = False
        for r in results:
            label = names.get(r["chain"], r["chain"])
            line = f"{label}: {r['checked']}/{r['records']} checked, head #{r['head_seq']} {r['head_hash']}"
            if r["ok"]:
                self.stdout.write(self.style.SUCCESS("OK      " + line))
            else:
                failed = True
                self.stdout.write(self.style.ERROR("FAILED  " + line))
                for e in r["errors"]:
                    self.stdout.write(f"        {e}")
        if failed:
            sys.exit(1)
