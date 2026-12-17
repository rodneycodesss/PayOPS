from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import re
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import desc, func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.exc import StaleDataError

from app.automation.cron_utils import ensure_utc
from app.models.accounting import ChartOfAccounts, JournalEntry, LedgerEntry
from app.models.audit import AuditLog
from app.models.automation import AutomationRule
from app.models.banking import BankTransaction
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment, PaymentAllocation
from app.models.reconciliation import (
    ReconciliationException,
    ReconciliationMatch,
    ReconciliationRun,
)
from app.models.tuma import Collection
from app.services.audit_service import AuditService
from app.services.posting_service import PostingService
from app.services.reconciliation_matcher import (
    evaluate_payment_candidates,
    normalize_code,
    normalize_kenya_phone,
)


class ReconciliationService:
    """
    Deterministic Multi-Tier Reconciliation Engine.

    Priority pipeline:
    1. Exact transaction reference match (R1_EXACT_TX_REF)
    2. Account number / invoice number extraction (R2_EXACT_INVOICE_REF, R2_ACCOUNT_NUMBER_MATCH)
    3. Phone number match + exact open invoice balance (R3_EXACT_AMOUNT_CUSTOMER)
    4. Exact amount + customer / date within configurable window (R4_EXACT_AMOUNT_DATE)
    5. Fuzzy match with deterministic confidence score (R5_FUZZY_MATCH)

    Outcomes:
    - MATCHED (confidence >= tenant threshold): atomically allocates + posts balanced ledger lines.
    - SUGGESTED (0.55 <= confidence < threshold): queues human one-click approval without mutating AR.
    - UNMATCHED (duplicate, ambiguous, or low confidence): diverts to exception queue.
    """

    @staticmethod
    def _is_postgres(db: AsyncSession) -> bool:
        try:
            bind = db.get_bind()
            return bind is not None and bind.dialect.name == "postgresql"
        except Exception:
            return False

    @classmethod
    async def _load_tenant_recon_config(
        cls,
        db: AsyncSession,
        tenant_id: str,
        default_date_window: int = 3,
    ) -> Dict[str, Any]:
        rule = (
            await db.execute(
                select(AutomationRule).where(
                    AutomationRule.tenant_id == tenant_id,
                    AutomationRule.rule_key == "auto_reconciliation",
                )
            )
        ).scalar_one_or_none()

        cfg = (rule.config_json or {}) if rule else {}
        return {
            "date_window_days": int(cfg.get("date_window_days", default_date_window)),
            "auto_match_threshold": Decimal(str(cfg.get("auto_match_threshold", "0.90"))),
            "suggested_min_score": Decimal(str(cfg.get("suggested_min_score", "0.55"))),
            "duplicate_window_minutes": int(cfg.get("duplicate_window_minutes", 60)),
        }

    @classmethod
    async def _detect_duplicate_payment(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment: Payment,
        duplicate_window_minutes: int,
    ) -> Optional[str]:
        """
        Detects duplicate incoming payments:
        1. Another reconciled/allocated payment shares the exact normalized provider_reference.
        2. Another allocated payment with identical amount, account reference, and customer/phone
           occurred within duplicate_window_minutes when no open balance remains.
        """
        norm_ref = (payment.provider_reference or "").strip().upper()
        if norm_ref:
            prior_same_ref = (
                await db.execute(
                    select(Payment).where(
                        Payment.tenant_id == tenant_id,
                        Payment.id != payment.id,
                        Payment.status == "SUCCEEDED",
                        Payment.allocated_amount > Decimal("0.00"),
                    )
                )
            ).scalars().all()
            for prior in prior_same_ref:
                if (prior.provider_reference or "").strip().upper() == norm_ref:
                    return (
                        f"Duplicate payment reference '{payment.provider_reference}' "
                        f"matches already allocated payment {prior.id}."
                    )

        pay_dt = ensure_utc(payment.payment_date or payment.created_at)
        window_start = pay_dt - timedelta(minutes=duplicate_window_minutes)
        norm_acc = normalize_code(payment.account_reference)
        norm_phone = normalize_kenya_phone(payment.sender_phone)
        if not norm_acc:
            return None

        recent_candidates = (
            await db.execute(
                select(Payment).where(
                    Payment.tenant_id == tenant_id,
                    Payment.id != payment.id,
                    Payment.status == "SUCCEEDED",
                    Payment.allocated_amount > Decimal("0.00"),
                    Payment.amount == payment.amount,
                )
            )
        ).scalars().all()
        for prior in recent_candidates:
            prior_dt = ensure_utc(prior.payment_date or prior.created_at)
            if prior_dt < window_start:
                continue
            if normalize_code(prior.account_reference) != norm_acc:
                continue
            same_payer = (
                (payment.customer_id and prior.customer_id == payment.customer_id)
                or (norm_phone and normalize_kenya_phone(prior.sender_phone) == norm_phone)
            )
            if not same_payer:
                continue
            # Check if invoice(s) referenced by norm_acc still have balance; if paid off -> duplicate burst
            matching_invs = (
                await db.execute(select(Invoice).where(Invoice.tenant_id == tenant_id))
            ).scalars().all()
            matching_open = [
                inv
                for inv in matching_invs
                if norm_acc == normalize_code(inv.invoice_number) and inv.balance_due > Decimal("0.00")
            ]
            if not matching_open:
                return (
                    f"Duplicate payment burst: KES {payment.amount:.2f} for reference "
                    f"'{payment.account_reference}' already settled by payment {prior.provider_reference}."
                )
        return None

    @classmethod
    async def _upsert_open_exception(
        cls,
        db: AsyncSession,
        tenant_id: str,
        run_id: str,
        reason: str,
        outcome: str,
        details: str,
        payment_id: Optional[str] = None,
        bank_transaction_id: Optional[str] = None,
        suggested_invoice_id: Optional[str] = None,
        suggested_rule: Optional[str] = None,
        confidence_score: Optional[Decimal] = None,
        match_reasons: Optional[Dict[str, Any]] = None,
    ) -> ReconciliationException:
        """Creates or updates an existing OPEN exception without duplicating queue rows across ticks."""
        existing: Optional[ReconciliationException] = None
        if payment_id:
            existing = (
                await db.execute(
                    select(ReconciliationException).where(
                        ReconciliationException.tenant_id == tenant_id,
                        ReconciliationException.payment_id == payment_id,
                        ReconciliationException.status == "OPEN",
                    )
                )
            ).scalar_one_or_none()
        elif bank_transaction_id:
            existing = (
                await db.execute(
                    select(ReconciliationException).where(
                        ReconciliationException.tenant_id == tenant_id,
                        ReconciliationException.bank_transaction_id == bank_transaction_id,
                        ReconciliationException.status == "OPEN",
                    )
                )
            ).scalar_one_or_none()

        if existing:
            existing.run_id = run_id
            existing.reason = reason
            existing.outcome = outcome
            existing.details = details
            existing.suggested_invoice_id = suggested_invoice_id
            existing.suggested_rule = suggested_rule
            existing.confidence_score = confidence_score
            existing.match_reasons = match_reasons
            return existing

        ex = ReconciliationException(
            tenant_id=tenant_id,
            run_id=run_id,
            payment_id=payment_id,
            bank_transaction_id=bank_transaction_id,
            reason=reason,
            outcome=outcome,
            suggested_invoice_id=suggested_invoice_id,
            suggested_rule=suggested_rule,
            confidence_score=confidence_score,
            match_reasons=match_reasons,
            details=details,
            status="OPEN",
        )
        db.add(ex)
        return ex

    @classmethod
    async def run_reconciliation(
        cls,
        db: AsyncSession,
        tenant_id: str,
        run_type: str = "AUTOMATIC",
        date_window_days: Optional[int] = None,
        user_id: Optional[str] = None,
    ) -> ReconciliationRun:
        """Executes a full concurrency-safe reconciliation cycle for the tenant."""
        cfg = await cls._load_tenant_recon_config(db, tenant_id, default_date_window=3)
        effective_window = date_window_days if date_window_days is not None else cfg["date_window_days"]
        threshold: Decimal = cfg["auto_match_threshold"]
        suggested_min: Decimal = cfg["suggested_min_score"]
        dup_window_mins: int = cfg["duplicate_window_minutes"]

        now_utc = datetime.now(timezone.utc)
        run = ReconciliationRun(
            tenant_id=tenant_id,
            run_type=run_type,
            status="RUNNING",
            started_at=now_utc,
            total_candidates=0,
            matched_count=0,
            exception_count=0,
        )
        db.add(run)
        await db.commit()
        await db.refresh(run)

        # 1. Fetch unallocated successful payments (using SKIP LOCKED on PostgreSQL)
        payment_stmt = (
            select(Payment)
            .where(
                Payment.tenant_id == tenant_id,
                Payment.status == "SUCCEEDED",
                Payment.unallocated_amount > Decimal("0.00"),
            )
            .order_by(Payment.payment_date.asc(), Payment.created_at.asc())
        )
        if cls._is_postgres(db):
            payment_stmt = payment_stmt.with_for_update(skip_locked=True)

        all_candidate_payments = list((await db.execute(payment_stmt)).scalars().all())
        # Filter out payments whose excess was already converted to customer credit
        candidate_payments = [
            p
            for p in all_candidate_payments
            if not ((p.metadata_json or {}).get("overpayment_credited") and p.allocated_amount > Decimal("0.00"))
        ]
        run.total_candidates = len(candidate_payments)

        if not candidate_payments:
            bank_matched, bank_ex = await cls.reconcile_bank_transactions(
                db=db,
                tenant_id=tenant_id,
                run=run,
                date_window_days=effective_window,
                commit=False,
            )
            run.matched_count = bank_matched
            run.exception_count = bank_ex
            run.status = "COMPLETED"
            run.completed_at = datetime.now(timezone.utc)
            run.summary_notes = (
                f"No unallocated candidate payments found. Bank credits matched={bank_matched}, exceptions={bank_ex}."
                if (bank_matched or bank_ex)
                else "No unallocated candidate payments found."
            )
            await db.commit()
            await db.refresh(run)
            return run

        # 2. Fetch open invoices (including PARTIALLY_PAID and OVERDUE for late payments)
        inv_stmt = (
            select(Invoice)
            .where(
                Invoice.tenant_id == tenant_id,
                Invoice.status.in_(["ISSUED_INTERNAL", "PARTIALLY_PAID", "OVERDUE"]),
                Invoice.balance_due > Decimal("0.00"),
            )
            .order_by(Invoice.issue_date.asc())
        )
        open_invoices = list((await db.execute(inv_stmt)).scalars().all())

        # 3. Pre-fetch customers indexed by id, normalized phone, and account number
        cust_res = await db.execute(select(Customer).where(Customer.tenant_id == tenant_id))
        customers: Dict[str, Customer] = {c.id: c for c in cust_res.scalars().all()}
        cust_by_phone: Dict[str, Customer] = {}
        cust_by_account: Dict[str, Customer] = {}
        for cust in customers.values():
            norm_p = normalize_kenya_phone(cust.phone)
            if norm_p:
                cust_by_phone[norm_p] = cust
            if cust.phone and cust.phone.strip():
                cust_by_phone.setdefault(cust.phone.strip(), cust)
            if cust.account_number:
                norm_a = normalize_code(cust.account_number)
                if norm_a:
                    cust_by_account[norm_a] = cust

        matched_count = 0
        suggested_count = 0
        exception_count = 0
        conflicts_skipped = 0

        for payment in candidate_payments:
            if payment.unallocated_amount <= Decimal("0.00"):
                continue

            dup_reason = await cls._detect_duplicate_payment(db, tenant_id, payment, dup_window_mins)
            if dup_reason:
                await cls._upsert_open_exception(
                    db=db,
                    tenant_id=tenant_id,
                    run_id=run.id,
                    payment_id=payment.id,
                    reason="DUPLICATE_PAYMENT",
                    outcome="UNMATCHED",
                    details=dup_reason,
                )
                exception_count += 1
                continue

            # Resolve customer by customer_id or normalized phone
            customer: Optional[Customer] = None
            if payment.customer_id and payment.customer_id in customers:
                customer = customers[payment.customer_id]
            else:
                norm_pay_phone = normalize_kenya_phone(payment.sender_phone)
                if norm_pay_phone and norm_pay_phone in cust_by_phone:
                    customer = cust_by_phone[norm_pay_phone]
                    payment.customer_id = customer.id
                elif payment.sender_phone and payment.sender_phone.strip() in cust_by_phone:
                    customer = cust_by_phone[payment.sender_phone.strip()]
                    payment.customer_id = customer.id

            result = evaluate_payment_candidates(
                payment=payment,
                customer=customer,
                open_invoices=open_invoices,
                customers_by_id=customers,
                customers_by_account=cust_by_account,
                date_window_days=effective_window,
            )

            if result.status == "AMBIGUOUS":
                await cls._upsert_open_exception(
                    db=db,
                    tenant_id=tenant_id,
                    run_id=run.id,
                    payment_id=payment.id,
                    reason="AMBIGUOUS_MATCH",
                    outcome="UNMATCHED",
                    details="; ".join(result.reasons),
                    match_reasons={"rule": result.rule_applied, "reasons": result.reasons},
                )
                exception_count += 1
                continue

            if result.status == "CANDIDATE" and result.invoice is not None:
                if result.resolved_customer and not payment.customer_id:
                    payment.customer_id = result.resolved_customer.id
                    customer = result.resolved_customer

                if result.confidence_score >= threshold:
                    # Outcome: MATCHED — allocate & post double-entry ledger atomically inside savepoint
                    target_inv = result.invoice
                    try:
                        async with db.begin_nested():
                            # Re-verify freshness inside savepoint to prevent concurrent double-allocation
                            fresh_pay = (
                                await db.execute(select(Payment).where(Payment.id == payment.id))
                            ).scalar_one()
                            fresh_inv = (
                                await db.execute(select(Invoice).where(Invoice.id == target_inv.id))
                            ).scalar_one()
                            if (
                                fresh_pay.unallocated_amount <= Decimal("0.00")
                                or fresh_inv.balance_due <= Decimal("0.00")
                            ):
                                conflicts_skipped += 1
                                continue

                            await cls._execute_allocation(
                                db=db,
                                run=run,
                                payment=fresh_pay,
                                invoice=fresh_inv,
                                customer=customer or result.resolved_customer,
                                rule_applied=result.rule_applied,
                                confidence=result.confidence_label,
                                confidence_score=result.confidence_score,
                                outcome="MATCHED",
                                match_reasons={
                                    "reasons": result.reasons,
                                    "invoice_number": fresh_inv.invoice_number,
                                },
                                user_id=user_id,
                            )
                            await db.flush()

                        matched_count += 1
                        if fresh_inv.balance_due <= Decimal("0.00") and target_inv in open_invoices:
                            open_invoices.remove(target_inv)
                    except (StaleDataError, IntegrityError):
                        conflicts_skipped += 1
                        continue
                elif result.confidence_score >= suggested_min:
                    # Outcome: SUGGESTED — requires one-click human confirmation
                    await cls._upsert_open_exception(
                        db=db,
                        tenant_id=tenant_id,
                        run_id=run.id,
                        payment_id=payment.id,
                        reason="SUGGESTED_MATCH",
                        outcome="SUGGESTED",
                        suggested_invoice_id=result.invoice.id,
                        suggested_rule=result.rule_applied,
                        confidence_score=result.confidence_score,
                        match_reasons={
                            "reasons": result.reasons,
                            "invoice_number": result.invoice.invoice_number,
                            "invoice_balance_due": str(result.invoice.balance_due),
                        },
                        details=(
                            f"Suggested match to {result.invoice.invoice_number} "
                            f"(score {result.confidence_score:.2f} < threshold {threshold:.2f}): "
                            + "; ".join(result.reasons)
                        ),
                    )
                    suggested_count += 1
                    exception_count += 1
                else:
                    await cls._upsert_open_exception(
                        db=db,
                        tenant_id=tenant_id,
                        run_id=run.id,
                        payment_id=payment.id,
                        reason="UNMATCHED_PAYMENT",
                        outcome="UNMATCHED",
                        details=f"No matching open invoices found for payment {payment.provider_reference} (KES {payment.unallocated_amount}).",
                    )
                    exception_count += 1
            else:
                await cls._upsert_open_exception(
                    db=db,
                    tenant_id=tenant_id,
                    run_id=run.id,
                    payment_id=payment.id,
                    reason="UNMATCHED_PAYMENT",
                    outcome="UNMATCHED",
                    details=f"No matching open invoices found for payment {payment.provider_reference} (KES {payment.unallocated_amount}).",
                )
                exception_count += 1

        # 4. Also reconcile any unmatched bank CSV credits against settled payments
        bank_matched, bank_ex = await cls.reconcile_bank_transactions(
            db=db,
            tenant_id=tenant_id,
            run=run,
            date_window_days=effective_window,
            commit=False,
        )

        run.matched_count = matched_count + bank_matched
        run.exception_count = exception_count + bank_ex
        run.status = "COMPLETED"
        run.completed_at = datetime.now(timezone.utc)
        run.summary_notes = (
            f"Completed run: {matched_count} matched ({suggested_count} suggested, "
            f"{exception_count} exceptions, {bank_matched} bank txs linked, "
            f"{conflicts_skipped} concurrency conflicts skipped)."
        )

        await db.commit()
        await db.refresh(run)
        return run

    @classmethod
    async def _execute_allocation(
        cls,
        db: AsyncSession,
        run: Optional[ReconciliationRun],
        payment: Payment,
        invoice: Invoice,
        customer: Optional[Customer],
        rule_applied: str,
        confidence: str,
        confidence_score: Decimal = Decimal("1.0000"),
        outcome: str = "MATCHED",
        match_reasons: Optional[Dict[str, Any]] = None,
        user_id: Optional[str] = None,
    ) -> Decimal:
        """
        Atomically allocates a payment to an invoice and posts balanced double-entry
        ledger lines inside the same database transaction:
        - Partial payments leave remainder open on Invoice
        - Overpayments credit customer.credit_balance and liability account 2110
        - Late payments are tagged with late days for audit & observability
        """
        allocation_amount = min(payment.unallocated_amount, invoice.balance_due)
        if allocation_amount <= Decimal("0.00"):
            return Decimal("0.00")

        allocation = PaymentAllocation(
            tenant_id=payment.tenant_id,
            payment_id=payment.id,
            invoice_id=invoice.id,
            allocated_amount=allocation_amount,
            currency="KES",
            status="ACTIVE",
        )
        db.add(allocation)

        invoice.paid_amount += allocation_amount
        invoice.balance_due = invoice.total_amount - invoice.paid_amount
        invoice.status = "PAID" if invoice.balance_due <= Decimal("0.00") else "PARTIALLY_PAID"

        payment.allocated_amount += allocation_amount
        payment.unallocated_amount = payment.amount - payment.allocated_amount

        overpayment_credited = Decimal("0.00")
        if payment.unallocated_amount > Decimal("0.00") and invoice.status == "PAID":
            if customer:
                overpayment_credited = payment.unallocated_amount
                customer.credit_balance += overpayment_credited
                meta = dict(payment.metadata_json or {})
                meta["overpayment_credited"] = True
                meta["overpayment_amount"] = str(overpayment_credited)
                payment.metadata_json = meta

        pay_dt = ensure_utc(payment.payment_date or payment.created_at) or datetime.now(timezone.utc)
        pay_date_only = pay_dt.date()
        is_late = bool(invoice.due_date and pay_date_only > invoice.due_date)
        late_days = (pay_date_only - invoice.due_date).days if is_late and invoice.due_date else 0
        time_to_match = max(0, int((datetime.now(timezone.utc) - pay_dt).total_seconds()))

        reasons_payload = dict(match_reasons or {})
        if is_late:
            reasons_payload["is_late_payment"] = True
            reasons_payload["late_days"] = late_days

        match = ReconciliationMatch(
            tenant_id=payment.tenant_id,
            run_id=run.id if run else None,
            payment_id=payment.id,
            invoice_id=invoice.id,
            rule_applied=rule_applied,
            confidence=confidence,
            confidence_score=confidence_score,
            outcome=outcome,
            match_reasons=reasons_payload or None,
            is_late_payment=is_late,
            time_to_match_seconds=time_to_match,
            matched_amount=allocation_amount,
            currency="KES",
        )
        db.add(match)
        await db.flush()

        # Post balanced double-entry ledger lines atomically inside the SAME DB transaction
        has_coa = (
            await db.execute(
                select(ChartOfAccounts.id).where(
                    ChartOfAccounts.tenant_id == payment.tenant_id,
                    ChartOfAccounts.code == "1200",
                )
            )
        ).scalar_one_or_none()
        if has_coa:
            journal = await PostingService.post_reconciliation_allocation(
                db=db,
                tenant_id=payment.tenant_id,
                payment=payment,
                invoice=invoice,
                match_id=match.id,
                allocation_amount=allocation_amount,
                overpayment_credited=overpayment_credited,
                user_id=user_id,
                commit=False,
            )
            if journal:
                match.journal_entry_id = journal.id

        # Close any previously OPEN exception on this payment cleanly
        open_exs = (
            await db.execute(
                select(ReconciliationException).where(
                    ReconciliationException.tenant_id == payment.tenant_id,
                    ReconciliationException.payment_id == payment.id,
                    ReconciliationException.status == "OPEN",
                )
            )
        ).scalars().all()
        for ex in open_exs:
            ex.status = "RESOLVED"
            ex.resolution_notes = f"Auto-resolved via {rule_applied}"
            ex.resolved_at = datetime.now(timezone.utc)

        from app.services.outbound_webhook_service import OutboundWebhookService

        await OutboundWebhookService.emit_event(
            db=db,
            tenant_id=payment.tenant_id,
            event_type="reconciliation.matched",
            event_id=f"reconciliation.matched:{match.id}",
            data={
                "match_id": match.id,
                "payment_id": payment.id,
                "invoice_id": invoice.id,
                "invoice_number": invoice.invoice_number,
                "matched_amount": str(allocation_amount),
                "rule_applied": rule_applied,
                "confidence": confidence,
                "invoice_status": invoice.status,
            },
            commit=False,
        )

        return allocation_amount

    @classmethod
    async def reconcile_bank_transactions(
        cls,
        db: AsyncSession,
        tenant_id: str,
        run: Optional[ReconciliationRun] = None,
        date_window_days: int = 3,
        commit: bool = True,
    ) -> Tuple[int, int]:
        """
        Matches unreconciled CREDIT BankTransaction lines against settled Payments.
        Creates ReconciliationMatch (linking bank_transaction_id + payment_id) or
        UNMATCHED_BANK_TX exceptions for unexpected/unlinked deposits.
        """
        bank_txs = list(
            (
                await db.execute(
                    select(BankTransaction)
                    .where(
                        BankTransaction.tenant_id == tenant_id,
                        BankTransaction.is_reconciled == False,
                        BankTransaction.transaction_type == "CREDIT",
                    )
                    .order_by(BankTransaction.transaction_date.asc())
                )
            ).scalars().all()
        )
        if not bank_txs:
            return 0, 0

        payments = list(
            (
                await db.execute(
                    select(Payment).where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                    )
                )
            ).scalars().all()
        )
        already_linked_ids = {
            row
            for row in (
                await db.execute(
                    select(BankTransaction.matched_payment_id).where(
                        BankTransaction.tenant_id == tenant_id,
                        BankTransaction.matched_payment_id.isnot(None),
                    )
                )
            ).scalars().all()
        }
        available_payments = [p for p in payments if p.id not in already_linked_ids]

        matched = 0
        exceptions = 0

        for btx in bank_txs:
            btx_ref_norm = normalize_code(btx.reference)
            btx_desc_norm = normalize_code(btx.description)

            # Tier 1: Exact reference or receipt substring match
            ref_hits = [
                p
                for p in available_payments
                if (
                    normalize_code(p.provider_reference) == btx_ref_norm
                    or (
                        len(normalize_code(p.provider_reference)) >= 5
                        and normalize_code(p.provider_reference) in btx_desc_norm
                    )
                )
                and p.amount == btx.amount
            ]

            chosen: Optional[Payment] = None
            rule_name = ""
            score = Decimal("0.0000")
            conf_label = "LOW"

            if len(ref_hits) == 1:
                chosen = ref_hits[0]
                rule_name = "B1_BANK_EXACT_REF"
                score = Decimal("0.9800")
                conf_label = "EXACT"
            elif len(ref_hits) == 0:
                # Tier 2: Single exact amount + date window match
                date_hits = [
                    p
                    for p in available_payments
                    if p.amount == btx.amount
                    and abs(
                        (
                            btx.transaction_date
                            - (
                                p.payment_date.date()
                                if isinstance(p.payment_date, datetime)
                                else p.payment_date
                            )
                        ).days
                    )
                    <= date_window_days
                ]
                if len(date_hits) == 1:
                    chosen = date_hits[0]
                    rule_name = "B2_BANK_AMOUNT_DATE"
                    score = Decimal("0.9000")
                    conf_label = "MEDIUM"

            if chosen:
                btx.is_reconciled = True
                btx.matched_payment_id = chosen.id
                available_payments.remove(chosen)
                db.add(
                    ReconciliationMatch(
                        tenant_id=tenant_id,
                        run_id=run.id if run else None,
                        payment_id=chosen.id,
                        bank_transaction_id=btx.id,
                        rule_applied=rule_name,
                        confidence=conf_label,
                        confidence_score=score,
                        outcome="MATCHED",
                        match_reasons={"bank_reference": btx.reference, "payment_ref": chosen.provider_reference},
                        matched_amount=btx.amount,
                        currency=btx.currency,
                    )
                )
                matched += 1
            else:
                await cls._upsert_open_exception(
                    db=db,
                    tenant_id=tenant_id,
                    run_id=run.id if run else "",
                    bank_transaction_id=btx.id,
                    reason="UNMATCHED_BANK_TX",
                    outcome="UNMATCHED",
                    details=f"Bank statement deposit '{btx.reference}' (KES {btx.amount:.2f}) has no matching payment.",
                )
                exceptions += 1

        if commit:
            await db.commit()
        return matched, exceptions

    @classmethod
    async def run_eod_settlement_reconciliation(
        cls,
        db: AsyncSession,
        tenant_id: str,
        target_date: Optional[date] = None,
        user_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        End-of-day three-way settlement & drift check:
        Compares cleared Tuma collections & settled payments vs posted GL clearing debits
        vs imported bank statement credits, alerting operators on any drift or imbalance.
        """
        check_date = target_date or datetime.now(timezone.utc).date()
        window_start = datetime(check_date.year, check_date.month, check_date.day, tzinfo=timezone.utc) - timedelta(days=1)
        window_end = window_start + timedelta(days=3)

        run = ReconciliationRun(
            tenant_id=tenant_id,
            run_type="EOD_SETTLEMENT",
            status="RUNNING",
            started_at=datetime.now(timezone.utc),
        )
        db.add(run)
        await db.flush()

        # 1. Cleared Tuma collections on target_date
        raw_collections = list(
            (
                await db.execute(
                    select(Collection).where(
                        Collection.tenant_id == tenant_id,
                        Collection.status == "CLEARED",
                        Collection.created_at >= window_start,
                        Collection.created_at < window_end,
                    )
                )
            ).scalars().all()
        )
        collections = [
            c for c in raw_collections if ensure_utc(c.created_at).date() == check_date
        ]
        tuma_collections_total = sum((c.amount for c in collections), Decimal("0.00"))
        unjournaled_collections = [c for c in collections if not c.ledger_entry_id]

        # 2. Settled Payments on target_date
        raw_payments = list(
            (
                await db.execute(
                    select(Payment).where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                        Payment.payment_date >= window_start,
                        Payment.payment_date < window_end,
                    )
                )
            ).scalars().all()
        )
        settled_payments = [
            p for p in raw_payments if ensure_utc(p.payment_date).date() == check_date
        ]
        mpesa_payments_total = sum(
            (p.amount for p in settled_payments if p.provider in ("TUMA", "TUMA_MPESA", "DARAJA")),
            Decimal("0.00"),
        )
        bank_payments_total = sum(
            (p.amount for p in settled_payments if p.provider not in ("TUMA", "TUMA_MPESA", "DARAJA")),
            Decimal("0.00"),
        )
        settled_payments_total = mpesa_payments_total + bank_payments_total

        # 3. General Ledger Debits on Clearing Accounts (1010 M-Pesa, 1020 Bank) for target_date
        clearing_coa = {
            c.code: c.id
            for c in (
                await db.execute(
                    select(ChartOfAccounts).where(
                        ChartOfAccounts.tenant_id == tenant_id,
                        ChartOfAccounts.code.in_(["1010", "1020"]),
                    )
                )
            ).scalars().all()
        }
        ledger_1010_debits = Decimal("0.00")
        ledger_1020_debits = Decimal("0.00")
        if clearing_coa:
            if "1010" in clearing_coa:
                ledger_1010_debits = Decimal(
                    str(
                        (
                            await db.execute(
                                select(func.coalesce(func.sum(LedgerEntry.amount), Decimal("0.00")))
                                .join(JournalEntry, LedgerEntry.journal_entry_id == JournalEntry.id)
                                .where(
                                    LedgerEntry.tenant_id == tenant_id,
                                    LedgerEntry.account_id == clearing_coa["1010"],
                                    LedgerEntry.entry_type == "DEBIT",
                                    JournalEntry.status == "POSTED",
                                    JournalEntry.entry_date == check_date,
                                )
                            )
                        ).scalar_one()
                    )
                )
            if "1020" in clearing_coa:
                ledger_1020_debits = Decimal(
                    str(
                        (
                            await db.execute(
                                select(func.coalesce(func.sum(LedgerEntry.amount), Decimal("0.00")))
                                .join(JournalEntry, LedgerEntry.journal_entry_id == JournalEntry.id)
                                .where(
                                    LedgerEntry.tenant_id == tenant_id,
                                    LedgerEntry.account_id == clearing_coa["1020"],
                                    LedgerEntry.entry_type == "DEBIT",
                                    JournalEntry.status == "POSTED",
                                    JournalEntry.entry_date == check_date,
                                )
                            )
                        ).scalar_one()
                    )
                )
        ledger_clearing_debits = ledger_1010_debits + ledger_1020_debits

        # 4. Imported Bank CSV Credits on target_date
        bank_credits_total = Decimal(
            str(
                (
                    await db.execute(
                        select(func.coalesce(func.sum(BankTransaction.amount), Decimal("0.00"))).where(
                            BankTransaction.tenant_id == tenant_id,
                            BankTransaction.transaction_type == "CREDIT",
                            BankTransaction.transaction_date == check_date,
                        )
                    )
                ).scalar_one()
            )
        )

        # 5. Trial Balance verification
        tb = await PostingService.generate_trial_balance(db, tenant_id, as_of_date=check_date)

        # Evaluate drift between cleared receipts and posted clearing debits
        receipt_vs_ledger_drift = settled_payments_total - ledger_clearing_debits
        tuma_vs_payment_drift = tuma_collections_total - sum(
            (p.amount for p in settled_payments if p.provider == "TUMA"),
            Decimal("0.00"),
        )
        # Flag bank CSV mismatch only if bank statement rows were imported for check_date
        bank_vs_tuma_bank_drift = Decimal("0.00")
        if bank_credits_total > Decimal("0.00") and bank_payments_total > Decimal("0.00"):
            bank_vs_tuma_bank_drift = bank_credits_total - bank_payments_total

        drift_detected = bool(
            receipt_vs_ledger_drift != Decimal("0.00")
            or tuma_vs_payment_drift != Decimal("0.00")
            or bank_vs_tuma_bank_drift != Decimal("0.00")
            or len(unjournaled_collections) > 0
            or not tb.is_balanced
        )

        notes = (
            f"EOD {check_date.isoformat()}: Tuma=KES {tuma_collections_total:.2f}, "
            f"Payments=KES {settled_payments_total:.2f}, GL Clearing=KES {ledger_clearing_debits:.2f}, "
            f"Bank Credits=KES {bank_credits_total:.2f}, Receipt-Ledger Drift=KES {receipt_vs_ledger_drift:.2f}."
        )

        if drift_detected:
            ex = ReconciliationException(
                tenant_id=tenant_id,
                run_id=run.id,
                reason="SETTLEMENT_DRIFT",
                outcome="UNMATCHED",
                details=notes,
                status="OPEN",
            )
            db.add(ex)
            db.add(
                Notification(
                    tenant_id=tenant_id,
                    channel="EMAIL",
                    recipient="ops@tenant",
                    subject=f"Settlement Drift Detected ({check_date.isoformat()})",
                    message_body=notes,
                    status="PENDING",
                )
            )
            run.exception_count = 1
        else:
            run.matched_count = len(settled_payments)

        run.total_candidates = len(settled_payments)
        run.status = "COMPLETED"
        run.completed_at = datetime.now(timezone.utc)
        run.summary_notes = notes

        await AuditService.log_event(
            db=db,
            action="EOD_SETTLEMENT_DRIFT_DETECTED" if drift_detected else "EOD_SETTLEMENT_BALANCED",
            resource_type="reconciliation_run",
            resource_id=run.id,
            tenant_id=tenant_id,
            actor_email=user_id or "scheduler",
            details={
                "target_date": check_date.isoformat(),
                "tuma_collections_total": str(tuma_collections_total),
                "settled_payments_total": str(settled_payments_total),
                "ledger_clearing_debits": str(ledger_clearing_debits),
                "bank_credits_total": str(bank_credits_total),
                "drift_amount": str(receipt_vs_ledger_drift),
                "drift_detected": drift_detected,
                "trial_balance_ok": tb.is_balanced,
            },
        )

        await db.commit()
        await db.refresh(run)

        return {
            "run_id": run.id,
            "target_date": check_date.isoformat(),
            "tuma_collections_total": str(tuma_collections_total),
            "settled_payments_total": str(settled_payments_total),
            "ledger_clearing_debits": str(ledger_clearing_debits),
            "bank_credits_total": str(bank_credits_total),
            "drift_amount": str(receipt_vs_ledger_drift),
            "drift_detected": drift_detected,
            "trial_balance_ok": tb.is_balanced,
        }

    @classmethod
    async def get_reconciliation_metrics(
        cls,
        db: AsyncSession,
        tenant_id: str,
    ) -> Dict[str, Any]:
        """Computes auto-match %, exception counts, and average time to match for observability."""
        total_settled = int(
            (
                await db.execute(
                    select(func.count(Payment.id)).where(
                        Payment.tenant_id == tenant_id,
                        Payment.status == "SUCCEEDED",
                    )
                )
            ).scalar_one()
        )
        matches = list(
            (
                await db.execute(
                    select(ReconciliationMatch).where(
                        ReconciliationMatch.tenant_id == tenant_id,
                        ReconciliationMatch.invoice_id.isnot(None),
                    )
                )
            ).scalars().all()
        )
        matched_payment_ids = {m.payment_id for m in matches if m.payment_id}
        auto_matched_payment_ids = {
            m.payment_id
            for m in matches
            if m.payment_id and m.outcome == "MATCHED" and m.rule_applied != "R5_MANUAL_ALLOCATION"
        }
        manual_matched_payment_ids = matched_payment_ids - auto_matched_payment_ids

        open_exceptions = list(
            (
                await db.execute(
                    select(ReconciliationException).where(
                        ReconciliationException.tenant_id == tenant_id,
                        ReconciliationException.status == "OPEN",
                    )
                )
            ).scalars().all()
        )
        suggested_count = sum(1 for ex in open_exceptions if ex.outcome == "SUGGESTED")

        timings = [m.time_to_match_seconds for m in matches if m.time_to_match_seconds is not None]
        avg_seconds = round(sum(timings) / len(timings), 2) if timings else None

        unreconciled_bank = int(
            (
                await db.execute(
                    select(func.count(BankTransaction.id)).where(
                        BankTransaction.tenant_id == tenant_id,
                        BankTransaction.is_reconciled == False,
                    )
                )
            ).scalar_one()
        )
        tb = await PostingService.generate_trial_balance(db, tenant_id)
        auto_rate = round((len(auto_matched_payment_ids) / total_settled) * 100.0, 2) if total_settled else 0.0

        return {
            "tenant_id": tenant_id,
            "total_settled_payments": total_settled,
            "matched_payments_count": len(matched_payment_ids),
            "auto_matched_count": len(auto_matched_payment_ids),
            "manual_matched_count": len(manual_matched_payment_ids),
            "suggested_count": suggested_count,
            "open_exceptions_count": len(open_exceptions),
            "auto_match_rate_pct": auto_rate,
            "avg_time_to_match_seconds": avg_seconds,
            "unreconciled_bank_transactions": unreconciled_bank,
            "ledger_balanced": tb.is_balanced,
        }

    @classmethod
    async def resolve_exception(
        cls,
        db: AsyncSession,
        tenant_id: str,
        exception_id: str,
        action: str,
        invoice_id: Optional[str],
        resolution_notes: str,
        user_id: Optional[str],
        actor_email: Optional[str] = None,
    ) -> ReconciliationException:
        """
        Resolves an exception manually inside a single transaction with balanced ledger posting & audit trail:
        - ALLOCATE_INVOICE: Manually matches payment (or approved SUGGESTED_MATCH) to selected invoice
        - RECORD_CUSTOMER_CREDIT: Credits unallocated payment to customer credit balance & 2110 liability
        - DISMISS: Closes exception without allocation
        """
        stmt = select(ReconciliationException).where(
            ReconciliationException.id == exception_id,
            ReconciliationException.tenant_id == tenant_id,
        )
        exception_rec = (await db.execute(stmt)).scalar_one_or_none()
        if not exception_rec:
            raise ValueError(f"Exception {exception_id} not found")

        if exception_rec.status == "RESOLVED":
            return exception_rec

        now_utc = datetime.now(timezone.utc)
        audit_actor = (actor_email or user_id or "system").strip()

        if action == "ALLOCATE_INVOICE":
            target_inv_id = invoice_id or exception_rec.suggested_invoice_id
            if not target_inv_id:
                raise ValueError("invoice_id is required for ALLOCATE_INVOICE action")

            target_invoice = (
                await db.execute(
                    select(Invoice).where(Invoice.id == target_inv_id, Invoice.tenant_id == tenant_id)
                )
            ).scalar_one_or_none()
            if not target_invoice:
                raise ValueError(f"Target invoice {target_inv_id} not found")

            payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.id == exception_rec.payment_id,
                        Payment.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if not payment:
                raise ValueError("Payment associated with this exception was not found")

            customer = (
                await db.execute(select(Customer).where(Customer.id == target_invoice.customer_id))
            ).scalar_one_or_none()

            await cls._execute_allocation(
                db=db,
                run=None,
                payment=payment,
                invoice=target_invoice,
                customer=customer,
                rule_applied="R5_MANUAL_ALLOCATION",
                confidence="MANUAL_CONFIRMED",
                confidence_score=Decimal("1.0000"),
                outcome="MANUAL_MATCHED",
                match_reasons={"notes": resolution_notes, "approved_from_reason": exception_rec.reason},
                user_id=user_id,
            )
            exception_rec.status = "RESOLVED"

        elif action == "RECORD_CUSTOMER_CREDIT":
            payment = (
                await db.execute(
                    select(Payment).where(
                        Payment.id == exception_rec.payment_id,
                        Payment.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if payment and payment.unallocated_amount > Decimal("0.00"):
                customer = (
                    await db.execute(select(Customer).where(Customer.id == payment.customer_id))
                ).scalar_one_or_none()
                if customer:
                    credit_amt = payment.unallocated_amount
                    customer.credit_balance += credit_amt
                    meta = dict(payment.metadata_json or {})
                    already_credited = bool(meta.get("overpayment_credited"))
                    meta["overpayment_credited"] = True
                    meta["overpayment_amount"] = str(credit_amt)
                    payment.metadata_json = meta

                    has_coa = (
                        await db.execute(
                            select(ChartOfAccounts.id).where(
                                ChartOfAccounts.tenant_id == tenant_id,
                                ChartOfAccounts.code == "2110",
                            )
                        )
                    ).scalar_one_or_none()
                    if has_coa and not already_credited:
                        from app.schemas.accounting import LedgerLineCreate

                        clearing_acct = (
                            "1010"
                            if payment.provider in ("TUMA", "TUMA_MPESA", "DARAJA")
                            else "1020"
                        )
                        pay_date = ensure_utc(payment.payment_date or payment.created_at).date()
                        await PostingService.create_and_post_journal(
                            db=db,
                            tenant_id=tenant_id,
                            entry_date=pay_date,
                            narration=f"Record unallocated customer credit ({payment.provider_reference})",
                            reference_type="ADJUSTMENT",
                            reference_id=payment.id,
                            lines=[
                                LedgerLineCreate(
                                    account_code=clearing_acct,
                                    entry_type="DEBIT",
                                    amount=credit_amt,
                                    description=f"Customer credit receipt ({payment.provider_reference})",
                                ),
                                LedgerLineCreate(
                                    account_code="2110",
                                    entry_type="CREDIT",
                                    amount=credit_amt,
                                    description="Customer Overpayment Credit Liability",
                                ),
                            ],
                            user_id=user_id,
                            commit=False,
                        )
            exception_rec.status = "RESOLVED"

        elif action == "DISMISS":
            exception_rec.status = "DISMISSED"
        else:
            raise ValueError(f"Invalid resolution action: {action}")

        exception_rec.resolution_notes = resolution_notes
        exception_rec.resolved_by = user_id
        exception_rec.resolved_at = now_utc

        await AuditService.log_event(
            db=db,
            action="RECONCILIATION_EXCEPTION_RESOLVED",
            resource_type="reconciliation_exception",
            resource_id=exception_rec.id,
            tenant_id=tenant_id,
            actor_email=audit_actor,
            details={
                "action": action,
                "invoice_id": invoice_id or exception_rec.suggested_invoice_id,
                "notes": resolution_notes,
                "payment_id": exception_rec.payment_id,
            },
        )

        await db.commit()
        await db.refresh(exception_rec)
        return exception_rec

    @classmethod
    async def bulk_approve_suggested(
        cls,
        db: AsyncSession,
        tenant_id: str,
        exception_ids: List[str],
        notes: Optional[str] = None,
        user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Bulk-approves multiple open SUGGESTED reconciliation exceptions.
        Each item allocates cleanly with ledger posting and audit logging.
        """
        unique_ids = list(dict.fromkeys(eid.strip() for eid in exception_ids if eid and eid.strip()))
        approved_ids: List[str] = []
        skipped: List[Dict[str, str]] = []
        audit_actor = (actor_email or user_id or "system").strip()
        note_text = (notes or "Bulk approved suggested reconciliation match").strip()[:500]

        for eid in unique_ids:
            ex = (
                await db.execute(
                    select(ReconciliationException).where(
                        ReconciliationException.id == eid,
                        ReconciliationException.tenant_id == tenant_id,
                    )
                )
            ).scalar_one_or_none()
            if not ex:
                skipped.append({"id": eid, "reason": "Exception not found"})
                continue
            if ex.status != "OPEN":
                skipped.append({"id": eid, "reason": f"Exception already {ex.status}"})
                continue
            if not ex.suggested_invoice_id:
                skipped.append({"id": eid, "reason": "No suggested invoice attached"})
                continue
            try:
                await cls.resolve_exception(
                    db=db,
                    tenant_id=tenant_id,
                    exception_id=eid,
                    action="ALLOCATE_INVOICE",
                    invoice_id=ex.suggested_invoice_id,
                    resolution_notes=note_text,
                    user_id=user_id,
                    actor_email=audit_actor,
                )
                approved_ids.append(eid)
            except (ValueError, StaleDataError, IntegrityError) as exc:
                await db.rollback()
                skipped.append({"id": eid, "reason": str(exc)})

        if approved_ids:
            await AuditService.log_event(
                db=db,
                action="RECONCILIATION_BULK_APPROVED",
                resource_type="reconciliation_exception",
                resource_id=approved_ids[0],
                tenant_id=tenant_id,
                actor_email=audit_actor,
                details={
                    "approved_count": len(approved_ids),
                    "approved_ids": approved_ids,
                    "skipped_count": len(skipped),
                    "notes": note_text,
                },
            )
            await db.commit()

        return {
            "approved_count": len(approved_ids),
            "failed_count": len(skipped),
            "approved_ids": approved_ids,
            "skipped": skipped,
        }

    @classmethod
    async def split_allocate_exception(
        cls,
        db: AsyncSession,
        tenant_id: str,
        exception_id: str,
        allocations: List[Tuple[str, Decimal]],
        record_remaining_as_credit: bool,
        notes: str,
        user_id: Optional[str] = None,
        actor_email: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Splits a single payment exception across multiple open invoices inside one
        atomic database transaction, posting a single balanced double-entry journal
        and recording an immutable audit entry.
        """
        if not allocations:
            raise ValueError("At least one invoice allocation is required.")

        seen_invoices: set[str] = set()
        clean_allocs: List[Tuple[str, Decimal]] = []
        for inv_id, amt in allocations:
            if inv_id in seen_invoices:
                raise ValueError(f"Duplicate invoice '{inv_id}' in split allocation request.")
            seen_invoices.add(inv_id)
            dec_amt = Decimal(str(amt)).quantize(Decimal("0.01"))
            if dec_amt <= Decimal("0.00"):
                raise ValueError("Each split allocation amount must be greater than zero.")
            clean_allocs.append((inv_id, dec_amt))

        ex = (
            await db.execute(
                select(ReconciliationException).where(
                    ReconciliationException.id == exception_id,
                    ReconciliationException.tenant_id == tenant_id,
                )
            )
        ).scalar_one_or_none()
        if not ex:
            raise ValueError(f"Exception {exception_id} not found")
        if ex.status != "OPEN":
            raise ValueError(f"Exception is already {ex.status}")
        if not ex.payment_id:
            raise ValueError("Only payment exceptions can be split-allocated across invoices.")

        payment = (
            await db.execute(
                select(Payment).where(Payment.id == ex.payment_id, Payment.tenant_id == tenant_id)
            )
        ).scalar_one_or_none()
        if not payment:
            raise ValueError("Payment associated with this exception was not found.")

        total_requested = sum((amt for _, amt in clean_allocs), Decimal("0.00"))
        if total_requested > payment.unallocated_amount:
            raise ValueError(
                f"Split total (KES {total_requested:,.2f}) exceeds unallocated payment amount "
                f"(KES {payment.unallocated_amount:,.2f})."
            )

        invoices = {
            inv.id: inv
            for inv in (
                await db.execute(
                    select(Invoice).where(
                        Invoice.tenant_id == tenant_id,
                        Invoice.id.in_(list(seen_invoices)),
                    )
                )
            ).scalars().all()
        }
        resolved_pairs: List[Tuple[Invoice, Decimal]] = []
        for inv_id, dec_amt in clean_allocs:
            inv = invoices.get(inv_id)
            if not inv:
                raise ValueError(f"Invoice {inv_id} not found for this tenant.")
            if dec_amt > inv.balance_due:
                raise ValueError(
                    f"Allocation KES {dec_amt:,.2f} exceeds remaining balance KES {inv.balance_due:,.2f} "
                    f"on {inv.invoice_number}."
                )
            resolved_pairs.append((inv, dec_amt))

        pay_dt = ensure_utc(payment.payment_date or payment.created_at) or datetime.now(timezone.utc)
        pay_date_only = pay_dt.date()
        time_to_match = max(0, int((datetime.now(timezone.utc) - pay_dt).total_seconds()))

        created_matches: List[ReconciliationMatch] = []
        for inv, dec_amt in resolved_pairs:
            db.add(
                PaymentAllocation(
                    tenant_id=tenant_id,
                    payment_id=payment.id,
                    invoice_id=inv.id,
                    allocated_amount=dec_amt,
                    currency="KES",
                    status="ACTIVE",
                )
            )
            inv.paid_amount += dec_amt
            inv.balance_due = inv.total_amount - inv.paid_amount
            inv.status = "PAID" if inv.balance_due <= Decimal("0.00") else "PARTIALLY_PAID"

            is_late = bool(inv.due_date and pay_date_only > inv.due_date)
            late_days = (pay_date_only - inv.due_date).days if is_late and inv.due_date else 0

            match = ReconciliationMatch(
                tenant_id=tenant_id,
                run_id=ex.run_id,
                payment_id=payment.id,
                invoice_id=inv.id,
                rule_applied="R5_MANUAL_SPLIT",
                confidence="MANUAL_CONFIRMED",
                confidence_score=Decimal("1.0000"),
                outcome="MANUAL_MATCHED",
                match_reasons={
                    "split_notes": notes,
                    "invoice_number": inv.invoice_number,
                    **({"is_late_payment": True, "late_days": late_days} if is_late else {}),
                },
                is_late_payment=is_late,
                time_to_match_seconds=time_to_match,
                matched_amount=dec_amt,
                currency="KES",
            )
            db.add(match)
            created_matches.append(match)

        payment.allocated_amount += total_requested
        payment.unallocated_amount = payment.amount - payment.allocated_amount

        credit_added = Decimal("0.00")
        if record_remaining_as_credit and payment.unallocated_amount > Decimal("0.00"):
            cust_id = payment.customer_id or resolved_pairs[0][0].customer_id
            customer = (
                await db.execute(select(Customer).where(Customer.id == cust_id))
            ).scalar_one_or_none()
            if customer:
                credit_added = payment.unallocated_amount
                customer.credit_balance += credit_added
                meta = dict(payment.metadata_json or {})
                meta["overpayment_credited"] = True
                meta["overpayment_amount"] = str(credit_added)
                payment.metadata_json = meta

        await db.flush()

        journal_entry_id: Optional[str] = None
        has_coa = (
            await db.execute(
                select(ChartOfAccounts.id).where(
                    ChartOfAccounts.tenant_id == tenant_id,
                    ChartOfAccounts.code == "1200",
                )
            )
        ).scalar_one_or_none()
        if has_coa:
            journal = await PostingService.post_reconciliation_allocations(
                db=db,
                tenant_id=tenant_id,
                payment=payment,
                invoice_allocations=resolved_pairs,
                reference_id=ex.id,
                reference_type="RECONCILIATION_SPLIT",
                overpayment_credited=credit_added,
                user_id=user_id,
                commit=False,
            )
            if journal:
                journal_entry_id = journal.id
                for m in created_matches:
                    m.journal_entry_id = journal.id

        now_utc = datetime.now(timezone.utc)
        audit_actor = (actor_email or user_id or "system").strip()
        ex.status = "RESOLVED"
        ex.resolution_notes = notes
        ex.resolved_by = user_id
        ex.resolved_at = now_utc

        await AuditService.log_event(
            db=db,
            action="RECONCILIATION_SPLIT_ALLOCATED",
            resource_type="reconciliation_exception",
            resource_id=ex.id,
            tenant_id=tenant_id,
            actor_email=audit_actor,
            details={
                "payment_id": payment.id,
                "allocations": [
                    {"invoice_id": inv.id, "invoice_number": inv.invoice_number, "amount": str(amt)}
                    for inv, amt in resolved_pairs
                ],
                "total_allocated": str(total_requested),
                "customer_credit_added": str(credit_added),
                "journal_entry_id": journal_entry_id,
                "notes": notes,
            },
        )

        await db.commit()
        await db.refresh(ex)

        hydrated_list = await cls.hydrate_exceptions(db, tenant_id, [ex])
        return {
            "exception": hydrated_list[0],
            "allocations_created": len(resolved_pairs),
            "total_allocated": total_requested,
            "customer_credit_added": credit_added,
            "journal_entry_id": journal_entry_id,
        }

    @classmethod
    async def hydrate_exceptions(
        cls,
        db: AsyncSession,
        tenant_id: str,
        exceptions: List[ReconciliationException],
    ) -> List[Dict[str, Any]]:
        """Batch-hydrates Payment, suggested Invoice/Customer, and BankTransaction details for UI."""
        if not exceptions:
            return []

        payment_ids = {ex.payment_id for ex in exceptions if ex.payment_id}
        invoice_ids = {ex.suggested_invoice_id for ex in exceptions if ex.suggested_invoice_id}
        bank_tx_ids = {ex.bank_transaction_id for ex in exceptions if ex.bank_transaction_id}

        payments_map: Dict[str, Payment] = {}
        if payment_ids:
            payments_map = {
                p.id: p
                for p in (
                    await db.execute(
                        select(Payment).where(Payment.tenant_id == tenant_id, Payment.id.in_(payment_ids))
                    )
                ).scalars().all()
            }

        invoices_map: Dict[str, Invoice] = {}
        customers_map: Dict[str, Customer] = {}
        if invoice_ids:
            invs = list(
                (
                    await db.execute(
                        select(Invoice).where(Invoice.tenant_id == tenant_id, Invoice.id.in_(invoice_ids))
                    )
                ).scalars().all()
            )
            invoices_map = {inv.id: inv for inv in invs}
            cust_ids = {inv.customer_id for inv in invs if inv.customer_id}
            if cust_ids:
                customers_map = {
                    c.id: c
                    for c in (
                        await db.execute(
                            select(Customer).where(Customer.tenant_id == tenant_id, Customer.id.in_(cust_ids))
                        )
                    ).scalars().all()
                }

        bank_tx_map: Dict[str, BankTransaction] = {}
        if bank_tx_ids:
            bank_tx_map = {
                b.id: b
                for b in (
                    await db.execute(
                        select(BankTransaction).where(
                            BankTransaction.tenant_id == tenant_id,
                            BankTransaction.id.in_(bank_tx_ids),
                        )
                    )
                ).scalars().all()
            }

        hydrated: List[Dict[str, Any]] = []
        for ex in exceptions:
            pay = payments_map.get(ex.payment_id) if ex.payment_id else None
            sugg_inv = invoices_map.get(ex.suggested_invoice_id) if ex.suggested_invoice_id else None
            sugg_cust = customers_map.get(sugg_inv.customer_id) if sugg_inv else None
            btx = bank_tx_map.get(ex.bank_transaction_id) if ex.bank_transaction_id else None

            hydrated.append({
                "id": ex.id,
                "tenant_id": ex.tenant_id,
                "run_id": ex.run_id,
                "payment_id": ex.payment_id,
                "bank_transaction_id": ex.bank_transaction_id,
                "reason": ex.reason,
                "outcome": ex.outcome,
                "suggested_invoice_id": ex.suggested_invoice_id,
                "suggested_rule": ex.suggested_rule,
                "confidence_score": ex.confidence_score,
                "match_reasons": ex.match_reasons,
                "details": ex.details,
                "status": ex.status,
                "resolution_notes": ex.resolution_notes,
                "resolved_by": ex.resolved_by,
                "resolved_at": ex.resolved_at,
                "created_at": ex.created_at,
                "payment_amount": pay.amount if pay else None,
                "payment_unallocated_amount": pay.unallocated_amount if pay else None,
                "payment_reference": pay.provider_reference if pay else None,
                "payment_provider": pay.provider if pay else None,
                "payment_sender_phone": pay.sender_phone if pay else None,
                "payment_sender_name": pay.sender_name if pay else None,
                "payment_account_reference": pay.account_reference if pay else None,
                "payment_date": pay.payment_date if pay else None,
                "suggested_invoice_number": sugg_inv.invoice_number if sugg_inv else None,
                "suggested_customer_name": sugg_cust.name if sugg_cust else None,
                "suggested_invoice_balance_due": sugg_inv.balance_due if sugg_inv else None,
                "bank_tx_reference": btx.reference if btx else None,
                "bank_tx_amount": btx.amount if btx else None,
                "bank_tx_description": btx.description if btx else None,
            })
        return hydrated

    @classmethod
    async def hydrate_matches(
        cls,
        db: AsyncSession,
        tenant_id: str,
        matches: List[ReconciliationMatch],
    ) -> List[Dict[str, Any]]:
        """Batch-hydrates invoice_number and payment_reference for matches list UI."""
        if not matches:
            return []
        inv_ids = {m.invoice_id for m in matches if m.invoice_id}
        pay_ids = {m.payment_id for m in matches if m.payment_id}

        inv_nums: Dict[str, str] = {}
        if inv_ids:
            inv_nums = {
                inv.id: inv.invoice_number
                for inv in (
                    await db.execute(
                        select(Invoice).where(Invoice.tenant_id == tenant_id, Invoice.id.in_(inv_ids))
                    )
                ).scalars().all()
            }
        pay_refs: Dict[str, str] = {}
        if pay_ids:
            pay_refs = {
                p.id: p.provider_reference
                for p in (
                    await db.execute(
                        select(Payment).where(Payment.tenant_id == tenant_id, Payment.id.in_(pay_ids))
                    )
                ).scalars().all()
            }

        return [
            {
                "id": m.id,
                "tenant_id": m.tenant_id,
                "run_id": m.run_id,
                "payment_id": m.payment_id,
                "invoice_id": m.invoice_id,
                "bank_transaction_id": m.bank_transaction_id,
                "rule_applied": m.rule_applied,
                "confidence": m.confidence,
                "confidence_score": m.confidence_score,
                "outcome": m.outcome,
                "journal_entry_id": m.journal_entry_id,
                "match_reasons": m.match_reasons,
                "is_late_payment": m.is_late_payment,
                "time_to_match_seconds": m.time_to_match_seconds,
                "matched_amount": m.matched_amount,
                "currency": m.currency,
                "invoice_number": inv_nums.get(m.invoice_id or ""),
                "payment_reference": pay_refs.get(m.payment_id or ""),
                "created_at": m.created_at,
            }
            for m in matches
        ]

    @classmethod
    async def list_reconciliation_audit_logs(
        cls,
        db: AsyncSession,
        tenant_id: str,
        limit: int = 50,
    ) -> List[AuditLog]:
        """Returns tenant-scoped audit trail entries for reconciliation decisions and runs."""
        stmt = (
            select(AuditLog)
            .where(
                AuditLog.tenant_id == tenant_id,
                or_(
                    AuditLog.action.like("RECONCILIATION%"),
                    AuditLog.action.like("EOD_SETTLEMENT%"),
                    AuditLog.resource_type.in_(["reconciliation_exception", "reconciliation_run"]),
                ),
            )
            .order_by(desc(AuditLog.created_at))
            .limit(limit)
        )
        return list((await db.execute(stmt)).scalars().all())
