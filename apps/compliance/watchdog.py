"""
Continuous monitoring of the invoice flow.

NITDA guideline Appendix 1 b(4), e(2), e(3): the SI monitors the data flow,
catches invoices that are stuck or failing, and keeps the system healthy.

findings() returns a list of {"severity", "code", "count", "message"}.
The compliance_watchdog task (every 15 minutes) logs them and emails
ALERT_EMAIL, repeating the same alert at most every SI_ALERT_REPEAT_MINUTES.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timedelta
from typing import Dict, List

from django.conf import settings
from django.core.cache import cache
from django.utils import timezone

logger = logging.getLogger("apps.compliance")

ERROR, WARNING = "error", "warning"
MAX_ATTEMPTS = 5


def _finding(severity, code, count, message) -> Dict:
    return {"severity": severity, "code": code, "count": count, "message": message}


def findings(include_app_health: bool = False, audit_limit: int = 200) -> List[Dict]:
    from apps.compliance import audit
    from apps.compliance.models import KeyStatus, SigningKey
    from apps.excel_intake.models import ExcelInvoice, ExcelRowStatus
    from apps.invoices.models import Invoice, InvoiceStatus

    now = timezone.now()
    stuck_before = now - timedelta(minutes=settings.SI_STUCK_MINUTES)
    stamp_before = now - timedelta(hours=settings.SI_STAMP_GRACE_HOURS)
    out: List[Dict] = []
    cleared = [InvoiceStatus.CLEARED, InvoiceStatus.WRITTEN_BACK]
    # Inactive clients (e.g. seed_demo_data's sample client) are never sent, so
    # their rows are not something anyone has to act on.
    invoices = Invoice.objects.filter(client__is_active=True)
    rows = ExcelInvoice.objects.filter(upload__client__is_active=True)

    stuck = (invoices.filter(status=InvoiceStatus.SUBMITTING, last_attempt_at__lt=stuck_before).count()
             + rows.filter(status=ExcelRowStatus.SUBMITTED, updated_at__lt=stuck_before).count())
    if stuck:
        out.append(_finding(ERROR, "STUCK_SUBMITTING", stuck,
                            f"{stuck} invoice(s) have been submitting for over {settings.SI_STUCK_MINUTES} minutes"))

    exhausted = (invoices.filter(status=InvoiceStatus.FAILED, submission_attempts__gte=MAX_ATTEMPTS).count()
                 + rows.filter(status=ExcelRowStatus.FAILED,
                                               submission_attempts__gte=MAX_ATTEMPTS).count())
    if exhausted:
        out.append(_finding(ERROR, "RETRIES_EXHAUSTED", exhausted,
                            f"{exhausted} invoice(s) failed {MAX_ATTEMPTS} times and need a person to fix them"))

    blocked = invoices.filter(status=InvoiceStatus.FAILED, error_code="COMPLIANCE_CHECK").count() \
        + rows.filter(status=ExcelRowStatus.FAILED, error_message__startswith="Not sent (SI checks)").count()
    if blocked:
        out.append(_finding(WARNING, "FAILED_SI_CHECKS", blocked,
                            f"{blocked} invoice(s) were not sent because the source data is incomplete or inconsistent"))

    no_stamp = (invoices.filter(status__in=cleared, qr_code="", csid="", cleared_at__lt=stamp_before).count()
                + rows.filter(status=ExcelRowStatus.CLEARED, qr_code="", csid="",
                                              cleared_at__lt=stamp_before).count())
    if no_stamp:
        out.append(_finding(WARNING, "MISSING_NRS_STAMP", no_stamp,
                            f"{no_stamp} cleared invoice(s) still have no QR code / CSID after "
                            f"{settings.SI_STAMP_GRACE_HOURS} hours"))

    not_written = invoices.filter(status=InvoiceStatus.CLEARED, cleared_at__lt=stamp_before) \
        .exclude(client__sage_client_id="").count()
    if not_written:
        out.append(_finding(WARNING, "NOT_WRITTEN_BACK", not_written,
                            f"{not_written} cleared invoice(s) have not been written back to Sage"))

    key = SigningKey.objects.filter(status=KeyStatus.ACTIVE).order_by("-activated_at").first()
    if key and key.activated_at < now - timedelta(days=settings.SI_KEY_MAX_AGE_DAYS):
        out.append(_finding(WARNING, "SIGNING_KEY_OLD", 1,
                            f"Signing key {key.kid} is older than {settings.SI_KEY_MAX_AGE_DAYS} days: "
                            "run manage.py si_keys rotate"))

    broken = [r for r in audit.verify_all(limit=audit_limit) if not r["ok"]]
    if broken:
        count = sum(len(r["errors"]) for r in broken)
        first = broken[0]["errors"][0]
        out.append(_finding(ERROR, "AUDIT_TAMPERED", count,
                            f"Audit trail check failed in {len(broken)} chain(s), e.g. {first}. "
                            "Run manage.py verify_audit"))

    if not getattr(settings, "FIELD_ENCRYPTION_KEYS", "") and not settings.DEBUG:
        out.append(_finding(WARNING, "ENCRYPTION_KEY_DERIVED", 1,
                            "FIELD_ENCRYPTION_KEYS is not set; credentials are encrypted with a key derived "
                            "from SECRET_KEY"))
    if not getattr(settings, "SI_LICENCE_NUMBER", ""):
        out.append(_finding(WARNING, "NO_SI_LICENCE", 1, "SI_LICENCE_NUMBER is not set (NITDA guideline s.12(ii))"))

    if include_app_health:
        out.extend(_app_health())
    return out


def _app_health() -> List[Dict]:
    from apps.core.models import ClientCompany
    from apps.firs.providers import get_provider

    out, seen = [], set()
    for company in ClientCompany.objects.filter(is_active=True):
        try:
            provider = get_provider(company)
        except Exception as exc:  # noqa: BLE001
            out.append(_finding(ERROR, "APP_NOT_CONFIGURED", 1, f"{company.name}: {exc}"))
            continue
        key = (provider.name, provider.base_url, tuple(sorted(provider.credentials.items())))
        if key in seen:
            continue
        seen.add(key)
        health = provider.health_check()
        if not health.get("success"):
            out.append(_finding(ERROR, "APP_UNREACHABLE", 1,
                                f"{provider.name} for {company.name}: {health.get('detail')}"))
    return out


def alert(items: List[Dict]) -> bool:
    """Email the findings to ALERT_EMAIL unless the same set was sent recently. True if sent."""
    if not items:
        return False
    for f in items:
        log = logger.error if f["severity"] == ERROR else logger.warning
        log("[compliance] %s: %s", f["code"], f["message"])
    recipient = getattr(settings, "ALERT_EMAIL", "")
    if not recipient:
        return False
    signature = hashlib.sha256("|".join(f"{f['code']}:{f['count']}" for f in items).encode()).hexdigest()
    cache_key = f"compliance:alert:{signature}"
    if cache.get(cache_key):
        return False
    from django.core.mail import send_mail
    errors = sum(1 for f in items if f["severity"] == ERROR)
    subject = f"[{settings.SI_NAME}] {errors} error(s), {len(items) - errors} warning(s) in the invoice flow"
    body = "\n".join(f"{f['severity'].upper():8} {f['code']}: {f['message']}" for f in items)
    send_mail(subject, body, getattr(settings, "DEFAULT_FROM_EMAIL", None) or settings.EMAIL_HOST_USER or None,
              [recipient], fail_silently=True)
    cache.set(cache_key, True, settings.SI_ALERT_REPEAT_MINUTES * 60)
    return True
