"""
Encrypt every stored credential with the current first FIELD_ENCRYPTION_KEYS key.

Run it once after upgrading (plaintext values from before encryption) and after
putting a new key first in FIELD_ENCRYPTION_KEYS (key rotation). Keep the old key
in the list until this has run.
"""

from django.core.management.base import BaseCommand

from apps.core.fields import EncryptedTextField, configured_keys
from apps.core.models import ClientCompany
from apps.compliance.models import SigningKey
from apps.excel_intake.models import EmailIngestConfig


class Command(BaseCommand):
    help = "Encrypt (or re-encrypt) stored credentials"

    def handle(self, **options):
        if not configured_keys():
            self.stdout.write(self.style.WARNING(
                "FIELD_ENCRYPTION_KEYS is not set: using a key derived from SECRET_KEY (development only)."))
        for model in (ClientCompany, EmailIngestConfig, SigningKey):
            fields = [f.name for f in model._meta.fields if isinstance(f, EncryptedTextField)]
            count = 0
            for obj in model.objects.all():
                obj.save(update_fields=fields)  # values are read decrypted and written with the current key
                count += 1
            self.stdout.write(f"{model.__name__}: {count} row(s), fields {', '.join(fields)}")
        self.stdout.write(self.style.SUCCESS("Done."))
