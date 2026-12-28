"""
Manage Eagle's ECDSA P-256 signing keys (NITDA guideline Appendix 1 d(2)).

    manage.py si_keys list
    manage.py si_keys rotate                      # new active key; the old one is retired
    manage.py si_keys revoke <kid> --reason "..."  # compromised key
    manage.py si_keys public <kid>                # public key PEM, for auditors

Private keys never leave the database (encrypted at rest); there is no export.
"""

from django.core.management.base import BaseCommand, CommandError

from apps.compliance import signing
from apps.compliance.models import KeyStatus, SigningKey


class Command(BaseCommand):
    help = "List, rotate or revoke the keys that sign Eagle's audit records"

    def add_arguments(self, parser):
        parser.add_argument("action", choices=["list", "rotate", "revoke", "public"])
        parser.add_argument("kid", nargs="?")
        parser.add_argument("--reason", default="")

    def handle(self, action, kid=None, reason="", **options):
        if action == "list":
            keys = SigningKey.objects.all()
            if not keys:
                self.stdout.write("No signing keys yet. One is made on the first submission, or run: si_keys rotate")
            for k in keys:
                self.stdout.write(f"{k.kid}  {k.status:8} {k.algorithm}  activated {k.activated_at:%Y-%m-%d}"
                                  + (f"  revoked {k.revoked_at:%Y-%m-%d}: {k.revocation_reason}" if k.revoked_at else ""))
        elif action == "rotate":
            key = signing.rotate()
            self.stdout.write(self.style.SUCCESS(f"New active key {key.kid}"))
        else:
            if not kid:
                raise CommandError(f"si_keys {action} needs a key id (see si_keys list)")
            try:
                key = SigningKey.objects.get(kid=kid)
            except SigningKey.DoesNotExist:
                raise CommandError(f"No key {kid}")
            if action == "public":
                self.stdout.write(key.public_key_pem)
                return
            if not reason:
                raise CommandError("Give --reason for the revocation")
            was_active = key.status == KeyStatus.ACTIVE
            signing.revoke(kid, reason)
            self.stdout.write(self.style.WARNING(f"Key {kid} revoked"))
            if was_active:
                new = signing.rotate()
                self.stdout.write(self.style.SUCCESS(f"New active key {new.kid}"))
