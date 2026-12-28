"""
The one way an intake pipeline hands an invoice to an Access Point Provider.

    from apps.compliance.gateway import transmit
    result = transmit(provider, mapped, client=company, source="SAGE200", source_ref=invoice.id)

transmit():
    1. runs the SI checks (apps.compliance.checks); problems stop the invoice here
    2. calls provider.submit(mapped)
    3. checks the APP's answer for the NRS identifiers (IRN, QR/CSID)
    4. appends a signed, hash-chained TransmissionRecord (apps.compliance.audit)

It returns the adapter's SubmissionResult with `warnings` and `audit_id` set,
and like the adapters it never raises for invoice or APP errors.
"""

from __future__ import annotations

import logging

from django.conf import settings

from apps.compliance import audit
from apps.compliance.checks import check_invoice, stamp_warnings
from apps.firs.providers.base import ProviderConfigError, ProviderStatus, SubmissionResult

logger = logging.getLogger("apps.compliance")


def transmit(provider, mapped, *, client=None, source: str, source_ref="") -> SubmissionResult:
    problems, warnings = check_invoice(mapped)
    name = getattr(provider, "name", "")
    if getattr(settings, "SANDBOX_ONLY", False):  # demo deployments: never reach a live APP
        try:
            provider.ensure_sandbox()
        except ProviderConfigError as exc:
            problems = [f"SANDBOX_ONLY is on and {name} is not in sandbox: {exc}"] + problems
    if problems:
        result = SubmissionResult(
            success=False, provider=name, error="Not sent (SI checks): " + "; ".join(problems),
            error_code="COMPLIANCE_CHECK", provider_status=ProviderStatus.FAILED,
        )
        logger.warning("[compliance] %s not sent: %s", mapped.get("invoice_number"), "; ".join(problems))
    else:
        result = provider.submit(mapped)
        if result.success:
            warnings += stamp_warnings(result)
    result.warnings = list(getattr(result, "warnings", []) or []) + warnings

    try:
        rec = audit.record(client=client, source=source, source_ref=str(source_ref or ""), mapped=mapped,
                           provider=name, result=result, blocked=bool(problems),
                           problems=problems, warnings=result.warnings)
        result.audit_id = str(rec.id)
    except Exception:  # noqa: BLE001 — the invoice outcome must reach the pipeline even if auditing fails
        logger.exception("[compliance] Audit record not written for %s", mapped.get("invoice_number"))
        result.warnings.append("audit record could not be written")
    return result
