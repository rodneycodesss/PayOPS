"""
Phase 7 KRA eTIMS Queue & Compliance Service:
- Operates in Manual Review mode by default (NEVER marks ACCEPTED or invents control numbers).
- Supports config-driven KRA OSCU and VSCU TaxAuthorityProvider adapters cleanly.
- Persists idempotent TaxSubmission queue items with exponential backoff retries on transient errors.
- Emits outbound `etims.updated` webhooks when submission statuses transition.
"""

from datetime import datetime, timedelta, timezone
import logging
from typing import Any, Dict, List, Optional, Tuple
import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.automation.cron_utils import ensure_utc
from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.integrations.etims.provider import (
    EtimsTransientError,
    KRAOSCUAdapter,
    KRAVSCUAdapter,
    NotConfiguredTaxAdapter,
    TaxAuthorityProvider,
    TaxSubmissionResult,
    resolve_etims_adapter,
)
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.tax import TaxSubmission
from app.models.tenants import Tenant
from app.services.audit_service import AuditService
from app.services.outbound_webhook_service import OutboundWebhookService


class EtimsQueueService:
    """Manages KRA eTIMS queuing, OSCU/VSCU adapter dispatch, and compliance retries."""

    ELIGIBLE_INVOICE_STATUSES = ("ISSUED_INTERNAL", "PARTIALLY_PAID", "PAID")
    TERMINAL_ETIMS_STATUSES = ("ACCEPTED", "MANUALLY_RECORDED")

    @classmethod
    async def enqueue_invoice(
        cls,
        db: AsyncSession,
        tenant_id: str,
        invoice_id: str,
        adapter_mode: Optional[str] = None,
        commit: bool = True,
    ) -> Tuple[TaxSubmission, bool]:
        """Idempotently enqueues an issued invoice into the eTIMS submission queue."""
        invoice = (
            await db.execute(
                select(Invoice)
                .where(Invoice.id == invoice_id, Invoice.tenant_id == tenant_id)
                .options(selectinload(Invoice.items), selectinload(Invoice.customer))
            )
        ).scalar_one_or_none()
        if not invoice:
            raise LookupError("Invoice not found.")
        if invoice.status == "DRAFT" or invoice.status == "CANCELLED":
            raise ValueError(f"Invoice in status {invoice.status} is not eligible for eTIMS queue.")

        idem_key = f"etims:{tenant_id}:{invoice.id}"
        existing = (
            await db.execute(
                select(TaxSubmission).where(
                    TaxSubmission.tenant_id == tenant_id,
                    TaxSubmission.idempotency_key == idem_key,
                )
            )
        ).scalar_one_or_none()
        if existing:
            return existing, False

        mode, adapter = resolve_etims_adapter(adapter_mode)
        invoice_snapshot = cls._build_invoice_snapshot(invoice)
        sub = TaxSubmission(
            tenant_id=tenant_id,
            invoice_id=invoice.id,
            provider=adapter.__class__.__name__ if mode != "MANUAL" else "ManualReviewTaxAdapter",
            adapter_mode=mode,
            status="PENDING",
            idempotency_key=idem_key,
            attempt_count=0,
            max_attempts=5,
            raw_request=invoice_snapshot,
            next_retry_at=datetime.now(timezone.utc),
        )
        db.add(sub)
        if invoice.etims_status in ("NOT_SUBMITTED", "FAILED"):
            invoice.etims_status = "PENDING_SUBMISSION"
        await db.flush()

        if commit:
            await db.commit()
            await db.refresh(sub)
        return sub, True

    @classmethod
    async def enqueue_eligible_invoices(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        adapter_mode: Optional[str] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """Scans issued invoices lacking an active/completed submission and enqueues them."""
        stmt = (
            select(Invoice)
            .where(
                Invoice.status.in_(cls.ELIGIBLE_INVOICE_STATUSES),
                Invoice.etims_status.in_(["NOT_SUBMITTED", "PENDING_SUBMISSION"]),
            )
            .options(selectinload(Invoice.items), selectinload(Invoice.customer))
            .order_by(Invoice.created_at.asc())
            .limit(100)
        )
        if tenant_id:
            stmt = stmt.where(Invoice.tenant_id == tenant_id)

        invoices = list((await db.execute(stmt)).scalars().all())
        enqueued = 0
        already_queued = 0
        for inv in invoices:
            _, created = await cls.enqueue_invoice(
                db=db,
                tenant_id=inv.tenant_id,
                invoice_id=inv.id,
                adapter_mode=adapter_mode,
                commit=False,
            )
            if created:
                enqueued += 1
            else:
                already_queued += 1

        if commit:
            await db.commit()
        return {"scanned": len(invoices), "enqueued": enqueued, "already_queued": already_queued}

    @staticmethod
    def _build_invoice_snapshot(invoice: Invoice) -> Dict[str, Any]:
        return {
            "invoice_id": invoice.id,
            "invoice_number": invoice.invoice_number,
            "issue_date": invoice.issue_date.isoformat(),
            "subtotal": str(invoice.subtotal),
            "tax_amount": str(invoice.tax_amount),
            "total_amount": str(invoice.total_amount),
            "currency": invoice.currency,
            "customer_name": invoice.customer.name if invoice.customer else None,
            "customer_kra_pin": invoice.customer.kra_pin if invoice.customer else None,
            "items": [
                {
                    "description": it.description,
                    "quantity": str(it.quantity),
                    "unit_price": str(it.unit_price),
                    "tax_rate": str(it.tax_rate),
                    "tax_amount": str(it.tax_amount),
                    "total_amount": str(it.total_amount),
                }
                for it in (invoice.items or [])
            ],
        }

    @classmethod
    async def process_queue(
        cls,
        db: AsyncSession,
        tenant_id: Optional[str] = None,
        adapter: Optional[TaxAuthorityProvider] = None,
        mode_override: Optional[str] = None,
        as_of: Optional[datetime] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        commit: bool = True,
    ) -> Dict[str, Any]:
        """
        Processes due PENDING/RETRYING eTIMS queue items.
        - In MANUAL mode: keeps queued items in manual review without inventing control numbers.
        - In OSCU/VSCU mode: submits via TaxAuthorityProvider, handles backoff retries cleanly.
        """
        now_utc = ensure_utc(as_of) or datetime.now(timezone.utc)
        mode, resolved_adapter = resolve_etims_adapter(mode_override, transport=transport)
        provider = adapter or resolved_adapter
        logger = get_structured_logger()

        stmt = (
            select(TaxSubmission)
            .where(TaxSubmission.status.in_(["PENDING", "RETRYING"]))
            .order_by(TaxSubmission.created_at.asc())
            .limit(50)
        )
        if tenant_id:
            stmt = stmt.where(TaxSubmission.tenant_id == tenant_id)

        rows = list((await db.execute(stmt)).scalars().all())
        due = [
            s
            for s in rows
            if s.next_retry_at is None or ensure_utc(s.next_retry_at) <= now_utc
        ]

        summary: Dict[str, Any] = {
            "mode": mode,
            "provider": provider.__class__.__name__,
            "checked": len(due),
            "accepted": 0,
            "rejected": 0,
            "retrying": 0,
            "failed": 0,
            "manual_pending": 0,
        }

        if not due:
            return summary

        if isinstance(provider, NotConfiguredTaxAdapter):
            for sub in due:
                sub.adapter_mode = "MANUAL"
                sub.provider = "ManualReviewTaxAdapter"
                sub.last_attempt_at = now_utc
                sub.error_message = None
            summary["manual_pending"] = len(due)
            if commit:
                await db.commit()
            return summary

        for sub in due:
            inv = (
                await db.execute(
                    select(Invoice)
                    .where(Invoice.id == sub.invoice_id, Invoice.tenant_id == sub.tenant_id)
                    .options(selectinload(Invoice.items), selectinload(Invoice.customer))
                )
            ).scalar_one_or_none()
            if not inv:
                sub.status = "FAILED"
                sub.error_message = "Associated invoice not found."
                summary["failed"] += 1
                continue

            if inv.etims_status in cls.TERMINAL_ETIMS_STATUSES:
                sub.status = inv.etims_status
                sub.control_number = inv.etims_control_number or inv.manual_recording_ref
                continue

            tenant = (
                await db.execute(select(Tenant).where(Tenant.id == sub.tenant_id))
            ).scalar_one()

            inv_dict = cls._build_invoice_snapshot(inv)
            tenant_dict = {"tenant_id": tenant.id, "name": tenant.name, "kra_pin": tenant.kra_pin}

            sub.adapter_mode = mode
            sub.provider = provider.__class__.__name__
            sub.attempt_count += 1
            sub.last_attempt_at = now_utc
            sub.raw_request = inv_dict

            try:
                result: TaxSubmissionResult = await provider.submit_invoice(inv_dict, tenant_dict)
            except EtimsTransientError as exc:
                sub.error_message = str(exc)[:500]
                if sub.attempt_count >= sub.max_attempts:
                    sub.status = "FAILED"
                    sub.next_retry_at = None
                    inv.etims_status = "FAILED"
                    summary["failed"] += 1
                    db.add(
                        Notification(
                            tenant_id=sub.tenant_id,
                            channel="EMAIL",
                            recipient=tenant.email,
                            subject=f"eTIMS Submission Failed for {inv.invoice_number}",
                            message_body=(
                                f"KRA eTIMS automated submission for {inv.invoice_number} exhausted "
                                f"{sub.attempt_count} attempts. Last error: {sub.error_message}"
                            ),
                            event_type="ETIMS_SUBMISSION_FAILED",
                            resource_type="tax_submission",
                            resource_id=sub.id,
                            status="PENDING",
                        )
                    )
                    await AuditService.log_event(
                        db=db,
                        action="ETIMS_QUEUE_FAILED",
                        resource_type="tax_submission",
                        resource_id=sub.id,
                        tenant_id=sub.tenant_id,
                        actor_email="system_etims_worker",
                        details={"invoice_number": inv.invoice_number, "error": sub.error_message},
                    )
                    await OutboundWebhookService.emit_event(
                        db=db,
                        tenant_id=sub.tenant_id,
                        event_type="etims.updated",
                        event_id=f"etims:{sub.id}:FAILED:{sub.attempt_count}",
                        data={
                            "submission_id": sub.id,
                            "invoice_id": inv.id,
                            "invoice_number": inv.invoice_number,
                            "etims_status": "FAILED",
                            "control_number": None,
                        },
                        commit=False,
                    )
                else:
                    backoff = 60 * (2 ** min(max(sub.attempt_count - 1, 0), 6))
                    sub.status = "RETRYING"
                    sub.next_retry_at = now_utc + timedelta(seconds=backoff)
                    summary["retrying"] += 1
                continue

            sub.raw_response = result.acknowledgement_data
            if result.status == "NOT_CONFIGURED":
                # Keep PENDING and avoid faking ACCEPTED or incrementing toward failure
                sub.attempt_count = max(0, sub.attempt_count - 1)
                sub.error_message = result.notes
                sub.next_retry_at = now_utc + timedelta(minutes=15)
                summary["manual_pending"] += 1
                continue

            if result.status == "ACCEPTED" and result.control_number:
                sub.status = "ACCEPTED"
                sub.control_number = result.control_number
                sub.qr_code_url = result.qr_code_url
                sub.error_message = None
                sub.submitted_at = now_utc
                sub.next_retry_at = None

                inv.etims_status = "ACCEPTED"
                inv.etims_control_number = result.control_number
                inv.etims_qr_code_url = result.qr_code_url
                inv.etims_submitted_at = now_utc
                summary["accepted"] += 1
            elif result.status == "REJECTED":
                sub.status = "REJECTED"
                sub.error_message = result.notes or "Rejected by KRA eTIMS"
                sub.submitted_at = now_utc
                sub.next_retry_at = None
                inv.etims_status = "REJECTED"
                summary["rejected"] += 1
            else:
                sub.status = result.status
                sub.submitted_at = now_utc

            await AuditService.log_event(
                db=db,
                action="ETIMS_QUEUE_PROCESSED",
                resource_type="tax_submission",
                resource_id=sub.id,
                tenant_id=sub.tenant_id,
                actor_email="system_etims_worker",
                details={
                    "invoice_number": inv.invoice_number,
                    "status": sub.status,
                    "control_number": sub.control_number,
                    "adapter_mode": sub.adapter_mode,
                },
            )
            await OutboundWebhookService.emit_event(
                db=db,
                tenant_id=sub.tenant_id,
                event_type="etims.updated",
                event_id=f"etims:{sub.id}:{sub.status}:{sub.attempt_count}",
                data={
                    "submission_id": sub.id,
                    "invoice_id": inv.id,
                    "invoice_number": inv.invoice_number,
                    "etims_status": inv.etims_status,
                    "control_number": sub.control_number,
                    "adapter_mode": sub.adapter_mode,
                },
                commit=False,
            )

        log_structured(logger, logging.INFO, "etims_queue_processed", **summary)
        if commit:
            await db.commit()
        return summary

    @classmethod
    async def retry_submission(
        cls,
        db: AsyncSession,
        tenant_id: str,
        submission_id: str,
        actor_id: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        adapter: Optional[TaxAuthorityProvider] = None,
    ) -> TaxSubmission:
        sub = (
            await db.execute(
                select(TaxSubmission).where(
                    TaxSubmission.id == submission_id,
                    TaxSubmission.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not sub:
            raise LookupError("Tax submission not found.")

        if sub.status in cls.TERMINAL_ETIMS_STATUSES:
            return sub

        sub.status = "PENDING"
        sub.next_retry_at = datetime.now(timezone.utc)
        sub.error_message = None
        if sub.attempt_count >= sub.max_attempts:
            sub.max_attempts = sub.attempt_count + 3
        await db.flush()

        await AuditService.log_event(
            db=db,
            action="ETIMS_SUBMISSION_RETRIED",
            resource_type="tax_submission",
            resource_id=sub.id,
            tenant_id=tenant_id,
            actor_id=actor_id,
            details={"invoice_id": sub.invoice_id},
        )
        await cls.process_queue(
            db=db,
            tenant_id=tenant_id,
            adapter=adapter,
            transport=transport,
            commit=True,
        )
        await db.refresh(sub)
        return sub

    @classmethod
    async def get_queue_summary(cls, db: AsyncSession, tenant_id: str) -> Dict[str, Any]:
        mode, adapter = resolve_etims_adapter()
        subs = list(
            (
                await db.execute(
                    select(TaxSubmission).where(TaxSubmission.tenant_id == tenant_id)
                )
            )
            .scalars()
            .all()
        )
        invs = list(
            (
                await db.execute(
                    select(Invoice).where(Invoice.tenant_id == tenant_id)
                )
            )
            .scalars()
            .all()
        )
        pending_count = sum(1 for s in subs if s.status in ("PENDING", "SUBMITTED"))
        retrying_count = sum(1 for s in subs if s.status == "RETRYING")
        failed_count = sum(1 for s in subs if s.status in ("FAILED", "REJECTED"))
        accepted_count = sum(1 for i in invs if i.etims_status == "ACCEPTED")
        manual_count = sum(1 for i in invs if i.etims_status == "MANUALLY_RECORDED")
        eligible_unqueued = sum(
            1
            for i in invs
            if i.status in cls.ELIGIBLE_INVOICE_STATUSES and i.etims_status == "NOT_SUBMITTED"
        )

        is_live_configured = False
        if isinstance(adapter, (KRAOSCUAdapter, KRAVSCUAdapter)):
            is_live_configured = adapter.is_configured

        return {
            "adapter_mode": mode,
            "adapter_class": "ManualReviewTaxAdapter" if mode == "MANUAL" else adapter.__class__.__name__,
            "is_live_configured": is_live_configured,
            "pending_queue": pending_count,
            "retrying": retrying_count,
            "failed_or_rejected": failed_count,
            "manually_recorded": manual_count,
            "kra_accepted": accepted_count,
            "eligible_unqueued_invoices": eligible_unqueued,
        }
