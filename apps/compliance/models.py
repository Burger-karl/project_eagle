"""
System Integrator compliance records.

SigningKey          Eagle's own ECDSA P-256 keys (FIPS 186). They sign every audit
                    record; the private key is encrypted at rest.
TransmissionRecord  One row per invoice Eagle hands to an Access Point Provider (or
                    refuses to hand over), from every intake path. Rows form a hash
                    chain per client and each row is signed, so a changed, deleted
                    or inserted row is detected by `manage.py verify_audit`.
"""

from django.db import models

from apps.core.fields import EncryptedTextField
from apps.core.models import ClientCompany, TimeStampedModel


class KeyStatus(models.TextChoices):
    ACTIVE  = "ACTIVE",  "Active: signs new records"
    RETIRED = "RETIRED", "Retired: verifies old records only"
    REVOKED = "REVOKED", "Revoked: compromised, records signed after revocation are invalid"


class SigningKey(TimeStampedModel):
    kid             = models.CharField(max_length=32, unique=True,
                                       help_text="First 32 hex chars of SHA-256 over the public key (DER)")
    algorithm       = models.CharField(max_length=30, default="ECDSA-P256-SHA256")
    public_key_pem  = models.TextField()
    private_key_pem = EncryptedTextField(help_text="PKCS#8 PEM, encrypted at rest")
    status          = models.CharField(max_length=10, choices=KeyStatus.choices, default=KeyStatus.ACTIVE,
                                       db_index=True)
    activated_at    = models.DateTimeField()
    retired_at      = models.DateTimeField(null=True, blank=True)
    revoked_at      = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(max_length=255, blank=True)

    class Meta:
        ordering = ["-activated_at"]

    def __str__(self):
        return f"{self.kid} ({self.status})"


class Source(models.TextChoices):
    SAGE200      = "SAGE200", "Sage 200"
    SAGE300      = "SAGE300", "Sage 300"
    EXCEL        = "EXCEL", "Excel"
    LINK_OPTIONS = "LINK_OPTIONS", "Link Options workbook"


class TransmissionRecord(TimeStampedModel):
    # ── Chain position ─────────────────────────────────────────
    client       = models.ForeignKey(ClientCompany, null=True, blank=True, on_delete=models.PROTECT,
                                     related_name="transmission_records")
    chain        = models.CharField(max_length=40, help_text="Client id, or 'global' without a client")
    seq          = models.PositiveIntegerField()
    recorded_at  = models.DateTimeField(db_index=True)

    # ── What was sent ─────────────────────────────────────────
    source         = models.CharField(max_length=20, choices=Source.choices)
    source_ref     = models.CharField(max_length=64, blank=True, db_index=True,
                                      help_text="Invoice / ExcelInvoice id in Eagle")
    invoice_number = models.CharField(max_length=100, blank=True, db_index=True)
    provider       = models.CharField(max_length=30, blank=True)
    blocked        = models.BooleanField(default=False,
                                         help_text="True when Eagle's own checks refused to send it")
    problems       = models.JSONField(default=list, blank=True)
    warnings       = models.JSONField(default=list, blank=True)
    payload        = models.JSONField(null=True, blank=True)
    payload_sha256 = models.CharField(max_length=64, blank=True)

    # ── What came back ────────────────────────────────────────
    success         = models.BooleanField(default=False)
    status_code     = models.IntegerField(null=True, blank=True)
    irn             = models.CharField(max_length=255, blank=True, db_index=True)
    csid            = models.TextField(blank=True)
    qr_code         = models.TextField(blank=True)
    provider_status = models.CharField(max_length=20, blank=True)
    error_code      = models.CharField(max_length=50, blank=True)
    error           = models.TextField(blank=True)
    response        = models.JSONField(null=True, blank=True)
    response_sha256 = models.CharField(max_length=64, blank=True)

    # ── Integrity ─────────────────────────────────────────────
    si_name      = models.CharField(max_length=120, blank=True)
    si_licence   = models.CharField(max_length=60, blank=True)
    key_id       = models.CharField(max_length=32)
    prev_hash    = models.CharField(max_length=64)
    entry_hash   = models.CharField(max_length=64, unique=True)
    signature    = models.TextField(help_text="Base64 DER ECDSA signature over entry_hash")

    class Meta:
        ordering = ["chain", "seq"]
        constraints = [models.UniqueConstraint(fields=["chain", "seq"], name="uniq_transmission_chain_seq")]

    def __str__(self):
        state = "blocked" if self.blocked else ("ok" if self.success else "failed")
        return f"#{self.seq} {self.invoice_number} {state}"
