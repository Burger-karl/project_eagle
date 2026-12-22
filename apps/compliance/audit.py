"""
Tamper-evident audit trail of everything Eagle hands to an Access Point Provider.

NITDA guideline Appendix 1 c(1), f(ii): an SI keeps audit logs of all invoices
generated and transmitted, stored so they cannot be altered unnoticed.

Each TransmissionRecord:
    - belongs to its client's chain; `seq` counts 1, 2, 3, ... with no gaps
    - stores the SHA-256 of the exact payload sent and of the APP's reply
    - hashes its own fields plus the previous record's hash (`entry_hash`)
    - is signed with Eagle's active ECDSA key (`signature` over `entry_hash`)

verify_chain() recomputes all of that. Edited, deleted or inserted rows show up
as a hash, signature or sequence error. Truncating the newest rows of a chain
cannot be seen from the chain alone: keep each chain's head hash (shown by
`manage.py verify_audit` and in compliance reports) somewhere outside Eagle.
"""

from __future__ import annotations

import hashlib
import logging
from datetime import timezone as dt_timezone
from typing import Dict, Iterable, List, Optional

from django.conf import settings
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.compliance import signing
from apps.compliance.models import TransmissionRecord

logger = logging.getLogger("apps.compliance")

GENESIS = "0" * 64


def chain_of(client) -> str:
    return str(client.pk) if client is not None else "global"


def _stamp(dt) -> str:
    return dt.astimezone(dt_timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def _content(r: TransmissionRecord) -> Dict:
    """Every field the hash and signature cover."""
    return {
        "chain": r.chain, "seq": r.seq, "recorded_at": _stamp(r.recorded_at),
        "source": r.source, "source_ref": r.source_ref, "invoice_number": r.invoice_number,
        "provider": r.provider, "blocked": r.blocked, "problems": r.problems, "warnings": r.warnings,
        "payload_sha256": r.payload_sha256,
        "success": r.success, "status_code": r.status_code, "irn": r.irn, "csid": r.csid,
        "qr_code": r.qr_code, "provider_status": r.provider_status,
        "error_code": r.error_code, "error": r.error, "response_sha256": r.response_sha256,
        "si_name": r.si_name, "si_licence": r.si_licence, "key_id": r.key_id, "prev_hash": r.prev_hash,
    }


def record(*, client, source: str, source_ref: str, mapped: Dict, provider: str, result,
           blocked: bool, problems: List[str], warnings: List[str]) -> TransmissionRecord:
    """Append one signed record to the client's chain."""
    payload = signing.normalise(result.payload) if result.payload else None
    response = signing.normalise(result.raw) if result.raw not in (None, "") else None
    now = timezone.now()
    now = now.replace(microsecond=(now.microsecond // 1000) * 1000)
    key = signing.active_key()
    chain = chain_of(client)

    for attempt in range(5):
        last = TransmissionRecord.objects.filter(chain=chain).order_by("-seq").only("seq", "entry_hash").first()
        rec = TransmissionRecord(
            client=client, chain=chain, seq=(last.seq + 1) if last else 1, recorded_at=now,
            source=source, source_ref=str(source_ref or "")[:64],
            invoice_number=str(mapped.get("invoice_number") or "")[:100], provider=provider or "",
            blocked=blocked, problems=list(problems), warnings=list(warnings),
            payload=payload, payload_sha256=signing.sha256_of(payload),
            success=bool(result.success), status_code=result.status_code,
            irn=str(result.irn or "")[:255], csid=str(result.csid or ""), qr_code=str(result.qr_code or ""),
            provider_status=str(result.provider_status or "")[:20],
            error_code=str(result.error_code or "")[:50], error=str(result.error or ""),
            response=response, response_sha256=signing.sha256_of(response),
            si_name=str(getattr(settings, "SI_NAME", "") or "")[:120],
            si_licence=str(getattr(settings, "SI_LICENCE_NUMBER", "") or "")[:60],
            key_id=key.kid, prev_hash=last.entry_hash if last else GENESIS,
        )
        data = signing.canonical(_content(rec))
        rec.entry_hash = hashlib.sha256(data).hexdigest()
        _, rec.signature = signing.sign(rec.entry_hash.encode(), key)
        try:
            with transaction.atomic():
                rec.save()
            return rec
        except IntegrityError:  # another worker took this seq; read the new head and retry
            if attempt == 4:
                raise
    raise RuntimeError("unreachable")


def record_problems(r: TransmissionRecord) -> List[str]:
    """Problems with one record on its own (not its place in the chain)."""
    problems = []
    if signing.sha256_of(r.payload) != r.payload_sha256:
        problems.append("stored payload does not match payload_sha256")
    if signing.sha256_of(r.response) != r.response_sha256:
        problems.append("stored response does not match response_sha256")
    entry_hash = hashlib.sha256(signing.canonical(_content(r))).hexdigest()
    if entry_hash != r.entry_hash:
        problems.append("record fields were changed after signing")
    reason = signing.verify(r.entry_hash.encode(), r.signature, r.key_id, signed_at=r.recorded_at)
    if reason:
        problems.append(reason)
    return problems


def verify_chain(chain: str, limit: Optional[int] = None) -> Dict:
    """
    Check one chain. With `limit`, only the newest `limit` records (and the link
    into the record before them) are checked.
    """
    qs = TransmissionRecord.objects.filter(chain=chain).order_by("seq")
    total = qs.count()
    start = max(total - limit, 0) if limit else 0
    records: Iterable[TransmissionRecord] = qs[start:] if start else qs
    errors: List[str] = []
    prev = None
    if start:
        prev = qs[start - 1]
    head = None
    expected_seq = prev.seq + 1 if prev else 1
    for r in records:
        if r.seq != expected_seq:
            errors.append(f"#{r.seq}: expected #{expected_seq}; records are missing")
        expected_prev = prev.entry_hash if prev else GENESIS
        if r.prev_hash != expected_prev:
            errors.append(f"#{r.seq}: does not link to the record before it")
        for p in record_problems(r):
            errors.append(f"#{r.seq} ({r.invoice_number}): {p}")
        prev, head = r, r
        expected_seq = r.seq + 1
    return {
        "chain": chain, "records": total, "checked": total - start,
        "head_seq": head.seq if head else (prev.seq if prev else 0),
        "head_hash": head.entry_hash if head else (prev.entry_hash if prev else GENESIS),
        "ok": not errors, "errors": errors,
    }


def chains() -> List[str]:
    return list(TransmissionRecord.objects.values_list("chain", flat=True).distinct().order_by("chain"))


def verify_all(limit: Optional[int] = None) -> List[Dict]:
    return [verify_chain(c, limit=limit) for c in chains()]
