"""
Compliance report: every invoice Eagle handed to an APP in a period.

NITDA guideline Appendix 1 f(ii): the SI produces reports for internal use and
for external audits by the e-invoicing authorities. Each row carries the
payload hash and whether its audit signature still verifies; the header names
the SI and each chain's head hash at the time of the report.
"""

from __future__ import annotations

import csv
import io
from datetime import date, datetime, time, timedelta
from typing import Dict, List, Optional

from django.conf import settings
from django.utils import timezone

COLUMNS = [
    "recorded_at", "client", "client_tin", "source", "source_ref", "invoice_number", "provider",
    "outcome", "irn", "has_qr_code", "has_csid", "provider_status", "error_code", "error",
    "problems", "warnings", "payload_sha256", "key_id", "seq", "entry_hash", "audit_check",
]


def _bounds(start: Optional[date], end: Optional[date]):
    tz = timezone.get_current_timezone()
    lo = timezone.make_aware(datetime.combine(start, time.min), tz) if start else None
    hi = timezone.make_aware(datetime.combine(end + timedelta(days=1), time.min), tz) if end else None
    return lo, hi


def rows(start: Optional[date] = None, end: Optional[date] = None, client_id=None) -> List[Dict]:
    from apps.compliance.audit import record_problems
    from apps.compliance.models import TransmissionRecord

    qs = TransmissionRecord.objects.select_related("client").order_by("recorded_at", "seq")
    lo, hi = _bounds(start, end)
    if lo:
        qs = qs.filter(recorded_at__gte=lo)
    if hi:
        qs = qs.filter(recorded_at__lt=hi)
    if client_id:
        qs = qs.filter(client_id=client_id)
    out = []
    for r in qs:
        problems = record_problems(r)
        out.append({
            "recorded_at": timezone.localtime(r.recorded_at).isoformat(timespec="seconds"),
            "client": r.client.name if r.client else "",
            "client_tin": r.client.tin if r.client else "",
            "source": r.source, "source_ref": r.source_ref, "invoice_number": r.invoice_number,
            "provider": r.provider,
            "outcome": "blocked" if r.blocked else ("accepted" if r.success else "rejected"),
            "irn": r.irn, "has_qr_code": bool(r.qr_code), "has_csid": bool(r.csid),
            "provider_status": r.provider_status, "error_code": r.error_code, "error": r.error[:500],
            "problems": "; ".join(r.problems or []), "warnings": "; ".join(r.warnings or []),
            "payload_sha256": r.payload_sha256, "key_id": r.key_id, "seq": r.seq, "entry_hash": r.entry_hash,
            "audit_check": "ok" if not problems else "FAILED: " + "; ".join(problems),
        })
    return out


def header() -> Dict:
    from apps.compliance import audit
    return {
        "system_integrator": settings.SI_NAME,
        "si_licence_number": settings.SI_LICENCE_NUMBER or "(not yet issued)",
        "generated_at": timezone.localtime().isoformat(timespec="seconds"),
        "chains": [{k: c[k] for k in ("chain", "records", "head_seq", "head_hash", "ok")}
                   for c in audit.verify_all()],
    }


def to_csv(data: List[Dict], head: Dict) -> str:
    buf = io.StringIO()
    buf.write(f"# System Integrator: {head['system_integrator']}  Licence: {head['si_licence_number']}\n")
    buf.write(f"# Generated: {head['generated_at']}\n")
    for c in head["chains"]:
        buf.write(f"# Chain {c['chain']}: {c['records']} records, head #{c['head_seq']} {c['head_hash']}"
                  f"{'' if c['ok'] else '  INTEGRITY CHECK FAILED'}\n")
    writer = csv.DictWriter(buf, fieldnames=COLUMNS)
    writer.writeheader()
    writer.writerows(data)
    return buf.getvalue()
