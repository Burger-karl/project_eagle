"""
Encryption at rest for credentials stored in the database.

NITDA's e-invoicing guideline (s.11, Appendix 1 c(4)) requires a System
Integrator to protect stored credentials with encryption; the APP client id /
secret "must be securely stored to prevent misuse".

    EncryptedTextField   a TextField whose value is Fernet-encrypted in the DB.

Keys come from settings.FIELD_ENCRYPTION_KEYS (comma-separated Fernet keys in
.env). The first key encrypts; every key is tried when decrypting, so a key is
rotated by putting the new one first and running `manage.py encrypt_credentials`.
Without FIELD_ENCRYPTION_KEYS (development, tests) a key is derived from
SECRET_KEY; production refuses to start without explicit keys.

Values written before this field existed are plaintext. They are read as they
are and encrypted the next time the row is saved (or by encrypt_credentials).
"""

import base64
import hashlib
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken, MultiFernet
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.db import models

PREFIX = "enc1:"


def _derived_key(secret: str) -> bytes:
    return base64.urlsafe_b64encode(hashlib.sha256(f"eagle-field-key:{secret}".encode()).digest())


def configured_keys():
    raw = getattr(settings, "FIELD_ENCRYPTION_KEYS", "") or ""
    if isinstance(raw, (list, tuple)):
        return [str(k).strip() for k in raw if str(k).strip()]
    return [k.strip() for k in str(raw).split(",") if k.strip()]


@lru_cache(maxsize=4)
def _fernet(keys: tuple, secret_key: str) -> MultiFernet:
    try:
        fernets = [Fernet(k.encode()) for k in keys]
    except (ValueError, TypeError) as exc:
        raise ImproperlyConfigured(
            "FIELD_ENCRYPTION_KEYS holds an invalid key. Make one with: "
            "python -c \"from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())\""
        ) from exc
    # The SECRET_KEY-derived key is always tried last, so values written before
    # explicit keys were configured stay readable.
    fernets.append(Fernet(_derived_key(secret_key)))
    return MultiFernet(fernets)


def fernet() -> MultiFernet:
    return _fernet(tuple(configured_keys()), settings.SECRET_KEY)


def is_encrypted(value) -> bool:
    return isinstance(value, str) and value.startswith(PREFIX)


def encrypt(value: str) -> str:
    if value in (None, "") or is_encrypted(value):
        return value
    return PREFIX + fernet().encrypt(str(value).encode()).decode()


def decrypt(value):
    if not is_encrypted(value):
        return value  # legacy plaintext, or empty
    try:
        return fernet().decrypt(value[len(PREFIX):].encode()).decode()
    except InvalidToken as exc:
        raise ImproperlyConfigured(
            "A stored credential cannot be decrypted with FIELD_ENCRYPTION_KEYS. "
            "The key it was written with has been removed from the list."
        ) from exc


class EncryptedTextField(models.TextField):
    """Stores the value Fernet-encrypted; Python code always sees plaintext."""

    description = "Text encrypted at rest"

    def from_db_value(self, value, expression, connection):
        return decrypt(value)

    def to_python(self, value):
        return decrypt(value)

    def get_prep_value(self, value):
        value = super().get_prep_value(value)
        return encrypt(value)


# ── Migration helpers ─────────────────────────────────────────

def encrypt_rows(app_label: str, model_name: str, fields):
    """RunPython forward: re-save the fields so existing plaintext is stored encrypted."""
    def forward(apps, schema_editor):
        model = apps.get_model(app_label, model_name)
        for obj in model.objects.using(schema_editor.connection.alias).all():
            obj.save(update_fields=list(fields))
    return forward


def decrypt_rows(app_label: str, model_name: str, fields):
    """RunPython reverse: write the values back as plaintext, bypassing the field's encryption."""
    def reverse(apps, schema_editor):
        model = apps.get_model(app_label, model_name)
        conn = schema_editor.connection
        qn = conn.ops.quote_name
        pk = model._meta.pk
        for obj in model.objects.using(conn.alias).all():
            for name in fields:
                column = model._meta.get_field(name).column
                with conn.cursor() as cursor:
                    cursor.execute(
                        f"UPDATE {qn(model._meta.db_table)} SET {qn(column)} = %s WHERE {qn(pk.column)} = %s",
                        [getattr(obj, name) or "", pk.get_db_prep_value(obj.pk, conn)],
                    )
    return reverse
