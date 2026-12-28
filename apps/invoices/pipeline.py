"""
Invoice Processing Pipeline
The central engine of Project Eagle.

This module orchestrates the complete invoice lifecycle:
    1. Read from Sage 200 (ODBC)
    2. Map to FIRS UBL fields
    3. Build UBL payload
    4. Validate buyer TIN
    5. Submit to FIRS
    6. Save IRN/CSID
    7. Write IRN back to Sage 200

Called by:
    - Celery tasks (background polling, every 5 minutes)
    - REST API views (manual trigger)
    - Management commands (bulk processing)
"""

import logging
from datetime import datetime, timezone
from typing import Dict, List, Optional

from django.utils import timezone as dj_timezone

from apps.core.models import ClientCompany
from apps.sage200.odbc_client import Sage200ODBCClient, Sage200ConnectionError, is_not_an_invoice
from apps.sage200.field_mapper import Sage200FieldMapper, MappingError
from apps.sage200.irn_writer import Sage200IRNWriter
from apps.firs.providers import get_provider
from apps.compliance.gateway import transmit
from apps.invoices.models import (
    Invoice, InvoiceLine, InvoiceStatus, InvoiceType,
    DocumentType, SubmissionLog
)
from utils.exceptions import PipelineError
from utils.logger import pipeline_logger

logger = logging.getLogger("apps.invoices")


class InvoicePipeline:
    """
    Full invoice processing pipeline for a single client company.

    Usage:
        pipeline = InvoicePipeline(company)
        results  = pipeline.run()
    """

    def __init__(self, company: ClientCompany):
        self.company  = company
        self.odbc     = Sage200ODBCClient(company)
        self._provider = None
        self.irn_writer = Sage200IRNWriter(company)

    @property
    def provider(self):
        """Access Point Provider adapter (DigiTax, Interswitch, ...) for this client."""
        if self._provider is None:
            self._provider = get_provider(self.company)
        return self._provider

    # ──────────────────────────────────────────────────────────
    # MAIN ENTRY POINT
    # ──────────────────────────────────────────────────────────

    def run(
        self,
        since: Optional[datetime] = None,
        limit: Optional[int] = None,
        after_id: Optional[int] = None,
    ) -> Dict:
        """
        Full pipeline run for this client:
            1. Pull new invoices from Sage 200
            2. Process each through to FIRS
            3. Return summary results

        Args:
            since: Only process invoices posted after this datetime.
                   If None, processes all pending invoices.
            limit: Most rows to read from Sage 200 in this run (default 500).
            after_id: Bookmark. Only read Sage rows with AutoIdx above this.

        After the run, `self.errors` lists invoices that could not be saved
        (for example the mapper rejected them) and `self.last_record_id` is the
        highest Sage AutoIdx that was read, to use as the next bookmark.

        Returns:
            {
                "pulled":    int,  # invoices read from Sage 200
                "submitted": int,  # successfully submitted to FIRS
                "cleared":   int,  # cleared by FIRS (IRN received)
                "failed":    int,  # failed submissions
                "skipped":   int,  # already processed
            }
        """
        logger.info(
            f"[Pipeline] Starting for client: {self.company.name}",
            extra={"client": self.company.name}
        )

        results = {"pulled": 0, "submitted": 0, "cleared": 0, "failed": 0, "skipped": 0}
        self.errors = []
        self.last_record_id = None

        # Step 1: Pull raw invoices from Sage 200 via ODBC
        try:
            raw_invoices = self.odbc.get_new_invoices(
                since=since, limit=limit or 500, after_id=after_id
            )
            results["pulled"] = len(raw_invoices)
            ids = [int(r["invoice_id"]) for r in raw_invoices if str(r.get("invoice_id", "")).isdigit()]
            self.last_record_id = max(ids) if ids else None
            logger.info(f"[Pipeline] Pulled {len(raw_invoices)} invoices from Sage 200")
        except Sage200ConnectionError as e:
            logger.error(f"[Pipeline] Cannot connect to Sage 200: {e}")
            raise PipelineError(f"Sage 200 connection failed: {e}")

        # Step 2: Process each invoice
        for raw in raw_invoices:
            outcome = self._process_single(raw)
            results[outcome] = results.get(outcome, 0) + 1

        logger.info(
            f"[Pipeline] Complete for {self.company.name}: {results}"
        )
        return results

    # ──────────────────────────────────────────────────────────
    # SINGLE INVOICE PROCESSING
    # ──────────────────────────────────────────────────────────

    def _process_single(self, raw: Dict, existing: Optional[Invoice] = None) -> str:
        """
        Process one invoice through the full pipeline.
        Returns: "submitted" | "cleared" | "failed" | "skipped"

        Pass `existing` to re-submit an invoice already in the middleware DB
        (manual submit / retry). Without it, invoices already seen are skipped.
        """
        sage_id     = str(raw.get("invoice_id", ""))
        invoice_num = raw.get("invoice_number", "?")

        # ── Check: not a tax invoice (customer receipt / refund)? ──
        if is_not_an_invoice(raw):
            if existing is not None:
                self._cancel_not_invoice(existing, raw)
            logger.info(f"[Pipeline] {invoice_num} is Sage code {raw.get('tr_type_code')}, not an invoice — not sent")
            return "skipped"

        # ── Check: Already processed? ─────────────────────────
        if existing is None and Invoice.objects.filter(
            client=self.company,
            sage_invoice_id=sage_id
        ).exists():
            logger.debug(f"[Pipeline] Invoice {invoice_num} already in system — skipping")
            return "skipped"

        invoice = existing
        try:
            # ── Step A: Map Sage 200 fields → FIRS UBL ────────
            mapper = Sage200FieldMapper(self.company, raw)
            mapped = mapper.map()

            # ── Step B: Validate buyer TIN (B2B only) ─────────
            if mapped.get("buyer_tin"):
                tin_result = self.provider.validate_tin(mapped["buyer_tin"])
                if tin_result.get("success") is False:
                    logger.warning(
                        f"[Pipeline] Buyer TIN invalid for {invoice_num}: "
                        f"{mapped['buyer_tin']}"
                    )
                    # Don't block — log warning and continue as B2C
                    mapped["buyer_tin"] = ""
                    mapped["invoice_type"] = InvoiceType.B2C

            # ── Step C: Save invoice record to our DB ─────────
            if invoice is None:
                invoice = self._save_invoice(mapped, sage_id, raw)
            else:
                self._refresh_invoice(invoice, mapped)

            invoice.status = InvoiceStatus.SUBMITTING
            invoice.submission_attempts += 1
            invoice.last_attempt_at = dj_timezone.now()
            invoice.app_provider = self.provider.name
            invoice.save(update_fields=[
                "status", "submission_attempts", "last_attempt_at", "app_provider"
            ])

            # ── Step D+E: SI checks, then build the payload and submit via the APP ──
            result  = transmit(self.provider, mapped, client=self.company,
                               source="SAGE200", source_ref=invoice.id).as_pipeline_result()
            payload = result.get("payload") or {}

            # Save exact payload sent, for audit trail
            invoice.ubl_payload = payload
            invoice.save(update_fields=["ubl_payload"])

            # Log this submission attempt
            self._log_submission(invoice, payload, result)

            # ── Step F: Handle FIRS response ───────────────────
            if result["success"]:
                return self._handle_success(invoice, result["data"], mapped)
            else:
                return self._handle_failure(invoice, result)

        except MappingError as e:
            logger.error(f"[Pipeline] Mapping error for {invoice_num}: {e}")
            if invoice:
                self._mark_failed(invoice, "MAPPING_ERROR", str(e))
            else:  # nothing was saved, so remember it or it would be lost
                self._remember_error(invoice_num, sage_id, e)
            return "failed"

        except Exception as e:
            logger.exception(f"[Pipeline] Unexpected error for {invoice_num}: {e}")
            if invoice:
                self._mark_failed(invoice, "UNKNOWN_ERROR", str(e))
            else:
                self._remember_error(invoice_num, sage_id, e)
            return "failed"

    def _remember_error(self, invoice_num, sage_id, error) -> None:
        if not hasattr(self, "errors"):
            self.errors = []
        self.errors.append({"number": str(invoice_num), "sage_id": sage_id, "reason": str(error)[:300]})

    # ──────────────────────────────────────────────────────────
    # SUCCESS HANDLER
    # ──────────────────────────────────────────────────────────

    def _handle_success(self, invoice: Invoice, firs_data: Dict, mapped: Dict) -> str:
        """
        FIRS cleared the invoice — save IRN/CSID and write back to Sage 200.
        """
        irn  = firs_data.get("irn", "") or firs_data.get("IRN", "")
        csid = firs_data.get("csid", "") or firs_data.get("CSID", "")
        qr   = firs_data.get("qrCode", "") or firs_data.get("qr_code", "")
        if not irn:
            # APP accepted the call but returned no IRN — do not mark cleared
            return self._handle_failure(
                invoice, {"error": {"code": "NO_IRN", "message": "APP response contained no IRN"}}
            )

        logger.info(
            f"[Pipeline] FIRS cleared invoice {invoice.sage_invoice_number}. "
            f"IRN: {irn}"
        )

        # Update invoice record
        invoice.status       = InvoiceStatus.CLEARED
        invoice.irn          = irn
        invoice.csid         = csid
        invoice.qr_code      = qr
        invoice.cleared_at   = dj_timezone.now()
        invoice.firs_response = firs_data.get("raw", firs_data)
        invoice.provider_invoice_id = firs_data.get("provider_invoice_id", "")
        invoice.provider_status     = firs_data.get("provider_status", "")
        invoice.provider_status_checked_at = dj_timezone.now()
        invoice.error_code    = ""
        invoice.error_message = ""
        invoice.save(update_fields=[
            "status", "irn", "csid", "qr_code",
            "cleared_at", "firs_response",
            "provider_invoice_id", "provider_status", "provider_status_checked_at",
            "error_code", "error_message"
        ])

        # Write IRN back to Sage 200
        try:
            written = self.irn_writer.write_irn(
                sage_invoice_id=invoice.sage_invoice_id,
                sage_invoice_number=invoice.sage_invoice_number,
                irn=irn,
                csid=csid,
            )
            if not written:  # no Sage API credentials: the IRN is in Eagle only
                return "cleared"
            invoice.status = InvoiceStatus.WRITTEN_BACK
            invoice.written_back_at = dj_timezone.now()
            invoice.save(update_fields=["status", "written_back_at"])
            logger.info(
                f"[Pipeline] IRN written back to Sage 200 for {invoice.sage_invoice_number}"
            )
        except Exception as e:
            # Write-back failed — invoice is still cleared, just not written back yet
            # Celery retry will attempt write-back again
            logger.error(
                f"[Pipeline] IRN write-back failed for {invoice.sage_invoice_number}: {e}"
            )

        return "cleared"

    # ──────────────────────────────────────────────────────────
    # FAILURE HANDLER
    # ──────────────────────────────────────────────────────────

    def _handle_failure(self, invoice: Invoice, result: Dict) -> str:
        """FIRS rejected or errored — mark for retry."""
        error = result.get("error", {})
        if isinstance(error, dict):
            code = error.get("code", error.get("errorCode", "FIRS_ERROR"))
            msg  = error.get("message", str(error))
        else:
            code = "FIRS_ERROR"
            msg  = str(error)

        logger.warning(
            f"[Pipeline] FIRS rejected {invoice.sage_invoice_number}: {code} — {msg}"
        )

        self._mark_failed(invoice, code, msg)

        # Schedule retry with exponential back-off. The invoice is already saved as
        # FAILED with FIRS's real error, so if the broker (Redis) is down we must not
        # let that exception reach _process_single, which would overwrite the real
        # error with a connection error.
        if getattr(self, "schedule_retries", True):
            from apps.invoices.tasks import retry_single_invoice
            attempts = invoice.submission_attempts
            delay_seconds = min(300 * (2 ** (attempts - 1)), 3600)  # max 1 hour
            try:
                retry_single_invoice.apply_async(
                    args=[str(invoice.id)],
                    countdown=delay_seconds
                )
            except Exception as exc:
                logger.warning(
                    f"[Pipeline] Could not schedule a retry for {invoice.sage_invoice_number}: {exc}. "
                    "It stays FAILED; retry it from the dashboard."
                )

        return "failed"

    # ──────────────────────────────────────────────────────────
    # DATABASE HELPERS
    # ──────────────────────────────────────────────────────────

    def _save_invoice(self, mapped: Dict, sage_id: str, raw: Dict) -> Invoice:
        """Create the Invoice record in the middleware database."""
        invoice = Invoice.objects.create(
            client=self.company,
            sage_invoice_id=sage_id,
            sage_invoice_number=mapped["invoice_number"],
            sage_account_ref=raw.get("account_ref", ""),
            invoice_type=mapped.get("invoice_type", InvoiceType.B2B),
            document_type=mapped.get("document_type", DocumentType.INVOICE),
            invoice_date=mapped["invoice_date"],
            due_date=mapped.get("due_date"),
            currency_code="NGN",
            supplier_tin=mapped["supplier_tin"],
            supplier_name=mapped["supplier_name"],
            supplier_address=mapped["supplier_address"],
            buyer_tin=mapped.get("buyer_tin", ""),
            buyer_name=mapped["buyer_name"],
            buyer_address=mapped["buyer_address"],
            net_amount=mapped["net_amount"],
            vat_amount=mapped["vat_amount"],
            gross_amount=mapped["gross_amount"],
            original_currency=mapped.get("original_currency", "NGN"),
            exchange_rate=mapped.get("exchange_rate"),
            status=InvoiceStatus.PENDING,
        )

        self._save_lines(invoice, mapped)

        logger.debug(
            f"[Pipeline] Saved invoice {invoice.sage_invoice_number} to middleware DB"
        )
        return invoice

    def _save_lines(self, invoice: Invoice, mapped: Dict) -> None:
        for line_data in mapped.get("lines", []):
            InvoiceLine.objects.create(
                invoice=invoice,
                line_number=int(line_data["line_number"]),
                description=line_data["description"],
                quantity=line_data["quantity"],
                unit_code=line_data.get("unit_code", "EA"),
                unit_price=line_data["unit_price"],
                line_net_amount=line_data["line_net_amount"],
                vat_rate=line_data.get("vat_rate", 7.5),
                vat_amount=line_data["vat_amount"],
                tax_category=line_data.get("tax_category", "S"),
            )

    def _refresh_invoice(self, invoice: Invoice, mapped: Dict) -> None:
        """A re-submitted invoice is re-mapped; store what will now be sent, not the old figures."""
        invoice.invoice_type  = mapped.get("invoice_type", invoice.invoice_type)
        invoice.document_type = mapped.get("document_type", invoice.document_type)
        invoice.buyer_tin     = mapped.get("buyer_tin", "")
        invoice.net_amount    = mapped["net_amount"]
        invoice.vat_amount    = mapped["vat_amount"]
        invoice.gross_amount  = mapped["gross_amount"]
        invoice.save(update_fields=["invoice_type", "document_type", "buyer_tin",
                                    "net_amount", "vat_amount", "gross_amount"])
        invoice.lines.all().delete()
        self._save_lines(invoice, mapped)

    def _cancel_not_invoice(self, invoice: Invoice, raw: Dict) -> None:
        Invoice.objects.filter(id=invoice.id).update(
            status=InvoiceStatus.CANCELLED,
            error_code="NOT_AN_INVOICE",
            error_message=(f"Sage code {raw.get('tr_type_code')} is a customer receipt/refund, "
                           "not a tax invoice. Not sent to FIRS."),
            next_retry_at=None,
        )

    def _mark_failed(self, invoice: Invoice, error_code: str, error_message: str):
        """Mark invoice as failed and schedule next retry time."""
        from datetime import timedelta
        attempts = invoice.submission_attempts
        next_retry = dj_timezone.now() + timedelta(
            seconds=min(300 * (2 ** attempts), 3600)
        )
        Invoice.objects.filter(id=invoice.id).update(
            status=InvoiceStatus.FAILED,
            error_code=error_code[:50],
            error_message=error_message[:1000],
            next_retry_at=next_retry,
        )

    def _log_submission(self, invoice: Invoice, payload: Dict, result: Dict):
        """Write a full audit log entry for this submission attempt."""
        SubmissionLog.objects.create(
            invoice=invoice,
            attempt_number=invoice.submission_attempts,
            endpoint=f"{result.get('provider', '')}:/invoices ({'b2c' if invoice.is_b2c else 'b2b'})",
            request_payload=payload,
            response_status=result.get("status_code"),
            response_body=result.get("data") or result.get("error"),
            success=result.get("success", False),
            duration_ms=result.get("duration_ms"),
            error="" if result.get("success") else str(result.get("error", "")),
        )
