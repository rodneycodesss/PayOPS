import hashlib
import hmac
import json
import logging
import uuid
from datetime import datetime, timezone, timedelta
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.automation.registry import get_structured_logger, log_structured
from app.core.config import settings
from app.core.security import decrypt_secret, mask_phone
from app.integrations.tuma.gateway import TumaGateway, TumaHttpGateway
from app.integrations.tuma.exceptions import TumaError, NotSupportedError
from app.models.tenants import Tenant
from app.models.tuma import (
    TumaChildAccount,
    TumaPaymentRequest,
    TumaWebhookEvent,
    Collection,
)
from app.models.payments import Payment
from app.services.audit_service import AuditService
from app.services.posting_service import PostingService
from app.services.webhook_ingest_service import WebhookIngestService
from app.schemas.accounting import LedgerLineCreate


class TumaCollectionService:
    """
    Manages Tuma STK push collection requests, raw-first webhook verification,
    idempotent settlement ingestion, status polling, payment sync, and ledger posting.
    """

    DEFAULT_TRIAL_COLLECTION_CAP = Decimal("80000.00")
    DEFAULT_TRIAL_DAYS = 14

    @classmethod
    async def check_trial_collection_limit(
        cls, db: AsyncSession, tenant_id: str, new_amount: Decimal
    ) -> Tuple[bool, Decimal, Decimal]:
        """
        Enforces server-side 14-day / KSh 80,000 trial limits while exempting
        active paid subscription plans.
        Returns: (is_allowed, total_collected, cap_limit)
        """
        from app.services.trial_service import TrialService

        allowed, total_collected, cap, _reason = await TrialService.check_collection_allowed(
            db=db,
            tenant_id=tenant_id,
            new_amount=new_amount,
        )
        return allowed, total_collected, cap

    @classmethod
    async def initiate_collection_request(
        cls,
        db: AsyncSession,
        tenant_id: str,
        amount: Decimal,
        phone: str,
        reference: str,
        invoice_id: Optional[str] = None,
        description: Optional[str] = None,
        gateway: Optional[TumaGateway] = None,
    ) -> TumaPaymentRequest:
        """
        Initiates an M-PESA STK Push prompt to the customer handset via the tenant's child account.
        """
        if amount <= Decimal("0.00"):
            raise ValueError("Payment amount must be greater than zero.")

        from app.services.trial_service import TrialService

        allowed, collected, cap, reason = await TrialService.check_collection_allowed(
            db, tenant_id, amount
        )
        if not allowed:
            sub = await TrialService.ensure_subscription(db, tenant_id, commit=False)
            raise ValueError(
                TrialService.format_collection_block_message(
                    reason=reason,
                    collected=collected,
                    cap=cap,
                    plan_code=sub.plan_code,
                )
            )

        stmt = select(TumaChildAccount).where(TumaChildAccount.tenant_id == tenant_id)
        child = (await db.execute(stmt)).scalar_one_or_none()

        if not child or child.status != "active":
            status_desc = child.status if child else "awaiting_settlement"
            raise ValueError(
                f"Collections are not active for this account (status: {status_desc}). "
                "Connect your settlement bank account in Business Settings -> Connections to start collecting."
            )

        if not child.api_key_encrypted:
            raise ValueError("Child profile has no encrypted API key. Contact platform support.")

        child_api_key = decrypt_secret(child.api_key_encrypted)

        t_stmt = select(Tenant).where(Tenant.id == tenant_id)
        tenant = (await db.execute(t_stmt)).scalar_one_or_none()
        if not tenant:
            raise ValueError("Tenant not found.")

        gw = gateway or TumaHttpGateway()
        child_token = await gw.authenticate_child(email=tenant.email, api_key=child_api_key)

        domain = getattr(settings, "DOMAIN", "payops.rodstartechdevs.co.ke").rstrip("/")
        if not domain.startswith("http"):
            domain = f"https://{domain}"
        callback_url = f"{domain}/api/v1/tuma/webhooks/{child.webhook_token}/stk"

        clean_phone = TumaHttpGateway.format_phone(phone)
        desc = description or f"Payment for {reference}"
        resp = await gw.initiate_stk_push(
            child_token=child_token,
            amount=amount,
            phone=clean_phone,
            callback_url=callback_url,
            description=desc,
        )

        checkout_id = resp.get("checkout_request_id") or f"ws_CO_{int(datetime.now().timestamp())}_{clean_phone[-4:]}"
        merchant_id = resp.get("merchant_request_id")

        pay_req = TumaPaymentRequest(
            tenant_id=tenant_id,
            checkout_request_id=checkout_id,
            merchant_request_id=merchant_id,
            amount=amount,
            phone_masked=mask_phone(clean_phone),
            reference=reference[:100],
            invoice_id=invoice_id,
            status="INITIATED",
        )
        db.add(pay_req)
        await db.commit()
        await db.refresh(pay_req)
        return pay_req

    @staticmethod
    def _extract_tuma_fields(payload: Dict[str, Any]) -> Dict[str, Any]:
        """Normalizes recorded Tuma native payloads and Daraja STK callback envelopes."""
        if "Body" in payload and "stkCallback" in payload.get("Body", {}):
            stk = payload["Body"]["stkCallback"]
            checkout_id = stk.get("CheckoutRequestID")
            result_code = stk.get("ResultCode")
            result_desc = stk.get("ResultDesc") or ""
            receipt = None
            amount = None
            phone = None
            for item in stk.get("CallbackMetadata", {}).get("Item", []):
                name = item.get("Name")
                val = item.get("Value")
                if name == "MpesaReceiptNumber":
                    receipt = str(val).strip()
                elif name == "Amount" and val is not None:
                    amount = Decimal(str(val))
                elif name == "PhoneNumber" and val is not None:
                    phone = str(val).strip()
            raw_status = "completed" if result_code == 0 else ("cancelled" if result_code == 1032 else ("timed_out" if result_code == 1037 else "failed"))
            return {
                "checkout_request_id": checkout_id,
                "transaction_id": receipt or checkout_id,
                "mpesa_receipt_number": receipt or "",
                "raw_status": raw_status,
                "result_code": result_code,
                "result_desc": result_desc,
                "amount": amount,
                "phone": phone,
            }

        inner = payload.get("data") if isinstance(payload.get("data"), dict) else payload
        checkout_id = inner.get("checkout_request_id") or inner.get("CheckoutRequestID")
        receipt = (
            inner.get("mpesa_receipt_number")
            or inner.get("receipt_number")
            or inner.get("MpesaReceiptNumber")
            or ""
        )
        raw_status = str(inner.get("status", "")).lower().strip()
        result_code = inner.get("result_code") if inner.get("result_code") is not None else inner.get("ResultCode")
        result_desc = inner.get("result_desc") or inner.get("ResultDesc") or inner.get("message") or ""
        raw_amount = inner.get("amount")
        amount = Decimal(str(raw_amount)) if raw_amount is not None else None
        phone = inner.get("phone") or inner.get("phone_number")
        tx_id = inner.get("transaction_id") or inner.get("id") or receipt or checkout_id
        return {
            "checkout_request_id": checkout_id,
            "transaction_id": str(tx_id) if tx_id else None,
            "mpesa_receipt_number": str(receipt).strip() if receipt else "",
            "raw_status": raw_status,
            "result_code": result_code,
            "result_desc": result_desc,
            "amount": amount,
            "phone": str(phone).strip() if phone else None,
        }

    @staticmethod
    def _minimize_payload_for_audit(payload: Dict[str, Any]) -> Dict[str, Any]:
        minimized = dict(payload)
        if "phone" in minimized and minimized["phone"]:
            minimized["phone"] = mask_phone(str(minimized["phone"]))
        if "customer_name" in minimized and minimized["customer_name"]:
            minimized["customer_name"] = "••••••••"
        return minimized

    @classmethod
    async def _upsert_reconcilable_payment(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment_req: TumaPaymentRequest,
        coll_ref: str,
        raw_phone: Optional[str],
        raw_webhook_id: Optional[str],
    ) -> Tuple[Payment, bool]:
        """
        Synchronizes settled Tuma collection into the normalized `payments` table
        for ReconciliationService consumption without creating duplicates.
        """
        stmt = select(Payment).where(
            Payment.tenant_id == tenant_id,
            Payment.provider.in_(["TUMA", "TUMA_MPESA"]),
            Payment.provider_reference == coll_ref,
        )
        existing = (await db.execute(stmt)).scalar_one_or_none()
        if existing:
            return existing, False

        payment = Payment(
            tenant_id=tenant_id,
            provider="TUMA_MPESA",
            provider_reference=coll_ref,
            checkout_request_id=payment_req.checkout_request_id,
            status="SUCCEEDED",
            amount=payment_req.amount,
            allocated_amount=Decimal("0.00"),
            unallocated_amount=payment_req.amount,
            currency="KES",
            sender_phone=raw_phone or payment_req.phone_masked,
            account_reference=payment_req.reference,
            webhook_event_id=raw_webhook_id,
            metadata_json={
                "source": "tuma_stk",
                "tuma_payment_request_id": payment_req.id,
                "invoice_id": payment_req.invoice_id,
            },
        )
        db.add(payment)
        await db.flush()
        return payment, True

    @classmethod
    async def process_webhook_callback(
        cls,
        db: AsyncSession,
        webhook_token: str,
        payload: Optional[Dict[str, Any]],
        raw_body_str: str,
        headers: Optional[Dict[str, Any]] = None,
        source_channel: str = "TUMA_WEBHOOK",
        skip_hmac: bool = False,
    ) -> Dict[str, Any]:
        """
        Processes inbound STK push callback or status poll result:
        1. Persists raw payload + sanitized headers FIRST in webhook_events.
        2. Verifies per-tenant token and optional HMAC signature.
        3. Enforces transaction/receipt idempotency before state transitions.
        4. Updates TumaPaymentRequest, Collection, Payment, balanced Ledger, and enqueues reconciliation.
        """
        raw_event = await WebhookIngestService.persist_raw_webhook_first(
            db=db,
            provider="TUMA",
            event_type=source_channel,
            raw_body_str=raw_body_str or json.dumps(payload or {}),
            headers=headers,
            payload=payload,
            tenant_id=None,
            commit=True,
        )

        # 1. Verify per-tenant webhook token (constant-time comparison against active record)
        child_stmt = select(TumaChildAccount).where(TumaChildAccount.webhook_token == webhook_token)
        child = (await db.execute(child_stmt)).scalar_one_or_none()
        if not child or not hmac.compare_digest(child.webhook_token, webhook_token):
            raw_event.processing_error = "Unknown or invalid webhook token"
            await db.commit()
            return {"status": "rejected", "detail": "Unknown or invalid webhook token.", "webhook_event_id": raw_event.id}

        tenant_id = child.tenant_id
        raw_event.tenant_id = tenant_id

        # 2. Verify HMAC signature if configured / required
        if not skip_hmac:
            raw_bytes = (raw_body_str or "{}").encode("utf-8")
            sig_ok, auth_status = WebhookIngestService.verify_hmac_signature(
                raw_body=raw_bytes,
                headers=headers,
                secret=settings.TUMA_WEBHOOK_SECRET,
                require_signature=settings.TUMA_REQUIRE_WEBHOOK_SIGNATURE,
            )
            if not sig_ok:
                raw_event.processing_error = f"Webhook authenticity check failed: {auth_status}"
                await AuditService.log_event(
                    db=db,
                    action="WEBHOOK_SIGNATURE_INVALID",
                    resource_type="tuma_webhook",
                    resource_id=raw_event.id,
                    tenant_id=tenant_id,
                    actor_email="tuma_webhook_ingress",
                    details={"authenticity_status": auth_status},
                )
                await db.commit()
                return {
                    "status": "unauthorized",
                    "detail": f"Webhook signature verification failed ({auth_status}).",
                    "webhook_event_id": raw_event.id,
                }
        else:
            auth_status = "POLL_VERIFIED"

        if payload is None:
            raw_event.processing_error = "Malformed or empty JSON payload"
            await db.commit()
            return {"status": "rejected", "detail": "Invalid JSON payload.", "webhook_event_id": raw_event.id}

        # 3. Extract normalized transaction fields
        parsed = cls._extract_tuma_fields(payload)
        checkout_id = parsed["checkout_request_id"]
        if not checkout_id:
            raw_event.processing_error = "Missing checkout_request_id"
            await db.commit()
            return {"status": "rejected", "detail": "Missing checkout_request_id.", "webhook_event_id": raw_event.id}

        mpesa_receipt = parsed["mpesa_receipt_number"]
        raw_status = parsed["raw_status"]
        tx_id = parsed["transaction_id"]

        # Skip finalization if polling returned an ongoing pending status
        if source_channel == "TUMA_STATUS_POLL" and raw_status in ("pending", "initiated", "processing") and parsed["result_code"] is None:
            raw_event.processed = True
            await db.commit()
            return {"status": "still_pending", "checkout_request_id": checkout_id}

        # 4. Transaction deduplication (tenant + checkout + receipt + status)
        dedupe_raw = f"{tenant_id}:{checkout_id}:{mpesa_receipt}:{raw_status}"
        dedupe_key = hashlib.sha256(dedupe_raw.encode("utf-8")).hexdigest()

        existing_evt = (
            await db.execute(select(TumaWebhookEvent).where(TumaWebhookEvent.dedupe_key == dedupe_key))
        ).scalar_one_or_none()
        if existing_evt:
            raw_event.processed = True
            await db.commit()
            return {"status": "duplicate_skipped", "detail": "Webhook event already processed.", "webhook_event_id": raw_event.id}

        tuma_evt = TumaWebhookEvent(
            tenant_id=tenant_id,
            webhook_event_id=raw_event.id,
            dedupe_key=dedupe_key,
            transaction_id=tx_id,
            checkout_request_id=checkout_id,
            mpesa_receipt=mpesa_receipt or None,
            raw_payload=cls._minimize_payload_for_audit(payload),
            raw_body_text=raw_body_str,
            headers_json=WebhookIngestService.sanitize_headers(headers),
            authenticity_status=auth_status,
            status="RECEIVED",
        )
        db.add(tuma_evt)
        await db.commit()

        # 5. Match against initiated STK payment request for this tenant
        req_stmt = select(TumaPaymentRequest).where(
            TumaPaymentRequest.tenant_id == tenant_id,
            TumaPaymentRequest.checkout_request_id == checkout_id,
        )
        payment_req = (await db.execute(req_stmt)).scalar_one_or_none()
        if not payment_req:
            tuma_evt.status = "QUARANTINED"
            tuma_evt.processing_error = f"Unmatched checkout_request_id: {checkout_id}"
            raw_event.processing_error = tuma_evt.processing_error
            await db.commit()
            return {"status": "quarantined", "detail": "Unmatched checkout_request_id.", "webhook_event_id": raw_event.id}

        # Prevent overwriting an already settled payment on out-of-order callbacks
        if payment_req.status == "SUCCEEDED":
            tuma_evt.status = "DUPLICATE_IGNORED"
            tuma_evt.processed_at = datetime.now(timezone.utc)
            raw_event.processed = True
            await db.commit()
            return {"status": "duplicate_skipped", "detail": "Transaction already settled SUCCEEDED.", "webhook_event_id": raw_event.id}

        # 6. Apply state machine transitions
        result_code = parsed["result_code"]
        result_desc = parsed["result_desc"]
        payment_id: Optional[str] = None

        if raw_status in ("completed", "success", "succeeded") or result_code == 0:
            payment_req.status = "SUCCEEDED"
            payment_req.result_code = 0
            payment_req.result_desc = result_desc or "Payment processed successfully"
            payment_req.mpesa_receipt = mpesa_receipt or payment_req.mpesa_receipt
            payment_req.completed_at = datetime.now(timezone.utc)

            coll_ref = mpesa_receipt or checkout_id
            coll_stmt = select(Collection).where(
                Collection.tenant_id == tenant_id,
                Collection.source_transaction_id == coll_ref,
            )
            existing_coll = (await db.execute(coll_stmt)).scalar_one_or_none()

            if not existing_coll:
                collection = Collection(
                    tenant_id=tenant_id,
                    source_transaction_id=coll_ref,
                    channel="TUMA_STK",
                    amount=payment_req.amount,
                    currency="KES",
                    payer_masked=payment_req.phone_masked,
                    reference=payment_req.reference,
                    status="CLEARED",
                    matched_invoice_id=payment_req.invoice_id,
                )
                db.add(collection)
                await db.flush()

                try:
                    entry_date = datetime.now(timezone.utc).date()
                    lines = [
                        LedgerLineCreate(
                            account_code="1010",
                            entry_type="DEBIT",
                            amount=payment_req.amount,
                            description=f"Tuma M-PESA collection {coll_ref}",
                        ),
                        LedgerLineCreate(
                            account_code="1200",
                            entry_type="CREDIT",
                            amount=payment_req.amount,
                            description=f"Payment received for {payment_req.reference}",
                        ),
                    ]
                    journal_entry = await PostingService.create_and_post_journal(
                        db=db,
                        tenant_id=tenant_id,
                        entry_date=entry_date,
                        narration=f"Tuma M-PESA STK Push settlement ({coll_ref})",
                        reference_type="PAYMENT",
                        reference_id=coll_ref,
                        lines=lines,
                    )
                    collection.ledger_entry_id = journal_entry.id
                except Exception as exc:
                    tuma_evt.processing_error = f"Ledger posting warning: {exc}"

            synced_payment, _ = await cls._upsert_reconcilable_payment(
                db=db,
                tenant_id=tenant_id,
                payment_req=payment_req,
                coll_ref=coll_ref,
                raw_phone=parsed["phone"],
                raw_webhook_id=raw_event.id,
            )
            payment_id = synced_payment.id
            await WebhookIngestService.enqueue_reconciliation_for_payment(
                db=db,
                tenant_id=tenant_id,
                payment_id=synced_payment.id,
                source=source_channel,
                commit=False,
            )
            from app.services.outbound_webhook_service import OutboundWebhookService

            await OutboundWebhookService.emit_event(
                db=db,
                tenant_id=tenant_id,
                event_type="collection.cleared",
                event_id=f"collection.cleared:{coll_ref}",
                data={
                    "collection_ref": coll_ref,
                    "payment_id": synced_payment.id,
                    "amount": str(payment_req.amount),
                    "currency": "KES",
                    "reference": payment_req.reference,
                    "invoice_id": payment_req.invoice_id,
                },
                commit=False,
            )
            await OutboundWebhookService.emit_event(
                db=db,
                tenant_id=tenant_id,
                event_type="payment.succeeded",
                event_id=f"payment.succeeded:{synced_payment.id}",
                data={
                    "payment_id": synced_payment.id,
                    "provider": synced_payment.provider,
                    "provider_reference": coll_ref,
                    "amount": str(payment_req.amount),
                    "currency": "KES",
                    "account_reference": payment_req.reference,
                },
                commit=False,
            )

        elif result_code == 1032 or raw_status in ("cancelled", "canceled"):
            payment_req.status = "CANCELLED"
            payment_req.result_code = 1032
            payment_req.result_desc = result_desc or "Request cancelled by user"
            payment_req.completed_at = datetime.now(timezone.utc)
        elif result_code == 1037 or raw_status in ("timed_out", "timeout"):
            payment_req.status = "TIMED_OUT"
            payment_req.result_code = 1037
            payment_req.result_desc = result_desc or "Handset timeout"
            payment_req.completed_at = datetime.now(timezone.utc)
        else:
            payment_req.status = "FAILED"
            payment_req.result_code = result_code or 1
            payment_req.result_desc = result_desc or "Payment request failed"
            payment_req.completed_at = datetime.now(timezone.utc)

        tuma_evt.status = "PROCESSED"
        tuma_evt.processed_at = datetime.now(timezone.utc)
        raw_event.processed = True
        await db.commit()

        return {
            "status": "processed",
            "payment_status": payment_req.status,
            "checkout_request_id": checkout_id,
            "payment_id": payment_id,
            "webhook_event_id": raw_event.id,
        }

    @classmethod
    async def sweep_pending_requests(
        cls, db: AsyncSession, timeout_minutes: int = 5
    ) -> int:
        """
        Sweeper Job:
        Transitions STK requests older than timeout_minutes with no callback
        into AWAITING_CONFIRMATION status (never marks failed or paid by guesswork).
        """
        cutoff = datetime.now(timezone.utc) - timedelta(minutes=timeout_minutes)
        stmt = select(TumaPaymentRequest).where(
            TumaPaymentRequest.status == "INITIATED",
            TumaPaymentRequest.created_at < cutoff,
        )
        pending_reqs = list((await db.execute(stmt)).scalars().all())

        for req in pending_reqs:
            req.status = "AWAITING_CONFIRMATION"
            req.result_desc = f"No callback received within {timeout_minutes} minutes. Awaiting late callback or statement match."

        if pending_reqs:
            await db.commit()
        return len(pending_reqs)

    @classmethod
    async def poll_pending_transactions(
        cls,
        db: AsyncSession,
        min_age_seconds: int = 60,
        max_age_hours: int = 24,
        tenant_id: Optional[str] = None,
        gateway: Optional[TumaGateway] = None,
    ) -> Dict[str, Any]:
        """
        Polls Tuma transaction-status lookup for pending/missing-webhook STK requests
        (INITIATED / AWAITING_CONFIRMATION), routing confirmed responses through the
        exact same idempotent callback processor. Handles NotSupportedError safely.
        """
        now_utc = datetime.now(timezone.utc)
        upper_cutoff = now_utc - timedelta(seconds=max(0, min_age_seconds))
        lower_cutoff = now_utc - timedelta(hours=max(1, max_age_hours))

        stmt = select(TumaPaymentRequest).where(
            TumaPaymentRequest.status.in_(["INITIATED", "AWAITING_CONFIRMATION"]),
            TumaPaymentRequest.created_at <= upper_cutoff,
            TumaPaymentRequest.created_at >= lower_cutoff,
        )
        if tenant_id:
            stmt = stmt.where(TumaPaymentRequest.tenant_id == tenant_id)
        stmt = stmt.order_by(TumaPaymentRequest.created_at.asc()).limit(50)

        pending_reqs = list((await db.execute(stmt)).scalars().all())
        gw = gateway or TumaHttpGateway()
        logger = get_structured_logger()

        summary: Dict[str, Any] = {
            "checked": len(pending_reqs),
            "updated": 0,
            "succeeded": 0,
            "failed_or_cancelled": 0,
            "still_pending": 0,
            "unsupported_skipped": 0,
            "errors": 0,
        }
        if not pending_reqs:
            return summary

        if isinstance(gw, TumaHttpGateway) and not settings.TUMA_STATUS_LOOKUP_ENABLED:
            summary["unsupported_skipped"] = len(pending_reqs)
            log_structured(
                logger,
                logging.INFO,
                "tuma_status_poll_disabled",
                pending_count=len(pending_reqs),
            )
            return summary

        tenant_ids = {r.tenant_id for r in pending_reqs}
        children = {
            c.tenant_id: c
            for c in (
                await db.execute(
                    select(TumaChildAccount).where(TumaChildAccount.tenant_id.in_(tenant_ids))
                )
            ).scalars().all()
        }
        tenants = {
            t.id: t
            for t in (
                await db.execute(select(Tenant).where(Tenant.id.in_(tenant_ids)))
            ).scalars().all()
        }

        token_cache: Dict[str, str] = {}

        for req in pending_reqs:
            child = children.get(req.tenant_id)
            tenant = tenants.get(req.tenant_id)
            if not child or not tenant or not child.api_key_encrypted:
                summary["errors"] += 1
                continue

            try:
                child_token = token_cache.get(req.tenant_id)
                if not child_token:
                    api_key = decrypt_secret(child.api_key_encrypted)
                    child_token = await gw.authenticate_child(email=tenant.email, api_key=api_key)
                    token_cache[req.tenant_id] = child_token

                status_payload = await gw.get_transaction_status(child_token, req.checkout_request_id)
                res = await cls.process_webhook_callback(
                    db=db,
                    webhook_token=child.webhook_token,
                    payload=status_payload,
                    raw_body_str=json.dumps(status_payload),
                    headers={"x-poll-source": "tuma-status-poller"},
                    source_channel="TUMA_STATUS_POLL",
                    skip_hmac=True,
                )
                if res.get("status") == "still_pending":
                    summary["still_pending"] += 1
                elif res.get("status") == "processed":
                    summary["updated"] += 1
                    if res.get("payment_status") == "SUCCEEDED":
                        summary["succeeded"] += 1
                    else:
                        summary["failed_or_cancelled"] += 1
            except NotSupportedError:
                summary["unsupported_skipped"] += 1
                log_structured(
                    logger,
                    logging.INFO,
                    "tuma_status_poll_unsupported",
                    checkout_request_id=req.checkout_request_id,
                    tenant_id=req.tenant_id,
                )
            except TumaError as exc:
                summary["errors"] += 1
                log_structured(
                    logger,
                    logging.WARNING,
                    "tuma_status_poll_error",
                    checkout_request_id=req.checkout_request_id,
                    tenant_id=req.tenant_id,
                    error=str(exc),
                )
            except Exception as exc:
                summary["errors"] += 1
                log_structured(
                    logger,
                    logging.ERROR,
                    "tuma_status_poll_unexpected_error",
                    checkout_request_id=req.checkout_request_id,
                    tenant_id=req.tenant_id,
                    error=str(exc),
                )

        return summary
