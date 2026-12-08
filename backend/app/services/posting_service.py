import uuid
from datetime import date, datetime, timezone
from decimal import Decimal
from typing import Any, Dict, List, Optional, Tuple
from sqlalchemy import event, inspect, select, func, and_, case
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, selectinload

from app.models.accounting import ChartOfAccounts, JournalEntry, LedgerEntry
from app.models.invoices import Invoice
from app.models.payments import Payment
from app.schemas.accounting import (
    JournalEntryCreate,
    LedgerLineCreate,
    TrialBalanceAccountLine,
    TrialBalanceResponse,
)
from app.services.audit_service import AuditService


class UnbalancedJournalEntryError(ValueError):
    """Raised when journal debits do not equal credits."""
    pass


class ImmutableLedgerError(ValueError):
    """Raised when code attempts to mutate or delete a posted journal or ledger entry."""
    pass


_IMMUTABLE_JOURNAL_FIELDS = {
    "tenant_id",
    "entry_number",
    "entry_date",
    "narration",
    "reference_type",
    "reference_id",
    "is_reversal",
    "reversed_entry_id",
    "posted_at",
    "posted_by",
}


def _track_touched_journal(session: Session, journal_id: Optional[str]) -> None:
    if not journal_id:
        return
    bucket = session.info.setdefault("_touched_journal_ids", set())
    bucket.add(journal_id)


def _get_journal_status(session: Session, journal_id: str) -> Optional[str]:
    with session.no_autoflush:
        res = session.execute(
            select(JournalEntry.status).where(JournalEntry.id == journal_id)
        ).scalar_one_or_none()
        return res


@event.listens_for(Session, "before_flush")
def _enforce_posted_ledger_immutability(session: Session, flush_context, instances) -> None:
    """
    Blocks in-place modification or deletion of POSTED/REVERSED journal and ledger rows.
    Corrections must happen via new reversing or adjusting entries.
    """
    for obj in list(session.deleted):
        if isinstance(obj, LedgerEntry):
            parent_status = _get_journal_status(session, obj.journal_entry_id)
            if parent_status in ("POSTED", "REVERSED"):
                raise ImmutableLedgerError(
                    "Posted ledger lines cannot be deleted; create a reversing or adjusting entry instead."
                )
        elif isinstance(obj, JournalEntry):
            hist = inspect(obj).attrs.status.history
            prior_status = hist.deleted[0] if hist.deleted else obj.status
            if prior_status in ("POSTED", "REVERSED"):
                raise ImmutableLedgerError(
                    "Posted journal entries cannot be deleted; create a reversing entry instead."
                )

    for obj in list(session.dirty):
        if isinstance(obj, LedgerEntry) and session.is_modified(obj, include_collections=False):
            parent_status = _get_journal_status(session, obj.journal_entry_id)
            if parent_status in ("POSTED", "REVERSED"):
                raise ImmutableLedgerError(
                    "Posted ledger lines cannot be modified; post an adjusting or reversing entry instead."
                )
            _track_touched_journal(session, obj.journal_entry_id)
        elif isinstance(obj, JournalEntry) and session.is_modified(obj, include_collections=False):
            state = inspect(obj)
            hist = state.attrs.status.history
            prior_status = hist.deleted[0] if hist.deleted else obj.status
            if prior_status in ("POSTED", "REVERSED"):
                if prior_status == "REVERSED" and hist.added:
                    raise ImmutableLedgerError(
                        "Reversed journal entries cannot transition status again."
                    )
                if prior_status == "POSTED" and hist.added and obj.status != "REVERSED":
                    raise ImmutableLedgerError(
                        "Posted journal entries may only transition to REVERSED via reverse_journal_entry."
                    )
                for field_name in _IMMUTABLE_JOURNAL_FIELDS:
                    attr_hist = state.attrs[field_name].history
                    if attr_hist.has_changes():
                        raise ImmutableLedgerError(
                            f"Field '{field_name}' on posted journal entry '{obj.entry_number}' is immutable."
                        )
            _track_touched_journal(session, obj.id)

    pending = session.info.setdefault("_pending_journal_objs", set())
    for obj in list(session.new):
        if (isinstance(obj, JournalEntry) and obj.status == "POSTED") or isinstance(obj, LedgerEntry):
            pending.add(obj)


@event.listens_for(Session, "after_flush")
def _collect_touched_journals(session: Session, flush_context) -> None:
    """Record POSTED JournalEntry IDs after flush once primary keys are assigned."""
    pending = session.info.pop("_pending_journal_objs", None) or ()
    for obj in pending:
        if isinstance(obj, JournalEntry) and obj.status == "POSTED":
            _track_touched_journal(session, obj.id)
        elif isinstance(obj, LedgerEntry):
            _track_touched_journal(session, obj.journal_entry_id)


@event.listens_for(Session, "before_commit")
def _enforce_posted_journal_balance(session: Session) -> None:
    """
    Verifies before COMMIT that every POSTED journal touched in this transaction
    has at least two lines and strictly equals sum(DEBIT) == sum(CREDIT).
    """
    if session.new or session.dirty or session.deleted:
        session.flush()
    journal_ids = session.info.get("_touched_journal_ids")
    if not journal_ids:
        return
    for jid in list(journal_ids):
        with session.no_autoflush:
            status = session.execute(
                select(JournalEntry.status).where(JournalEntry.id == jid)
            ).scalar_one_or_none()
            if status != "POSTED":
                continue
            row = session.execute(
                select(
                    func.count(LedgerEntry.id),
                    func.coalesce(
                        func.sum(case((LedgerEntry.entry_type == "DEBIT", LedgerEntry.amount), else_=Decimal("0.00"))),
                        Decimal("0.00"),
                    ),
                    func.coalesce(
                        func.sum(case((LedgerEntry.entry_type == "CREDIT", LedgerEntry.amount), else_=Decimal("0.00"))),
                        Decimal("0.00"),
                    ),
                ).where(LedgerEntry.journal_entry_id == jid)
            ).one()
        line_count, total_debits, total_credits = int(row[0] or 0), Decimal(str(row[1])), Decimal(str(row[2]))
        if line_count < 2 or total_debits != total_credits:
            raise UnbalancedJournalEntryError(
                f"Journal {jid} violates double-entry balance: lines={line_count}, debits={total_debits}, credits={total_credits}"
            )


@event.listens_for(Session, "after_commit")
def _clear_touched_journals_on_commit(session: Session) -> None:
    session.info.pop("_touched_journal_ids", None)


@event.listens_for(Session, "after_rollback")
def _clear_touched_journals_on_rollback(session: Session) -> None:
    if not session.in_transaction():
        session.info.pop("_touched_journal_ids", None)


class PostingService:
    """
    Single designated authority for writing to double-entry general ledger tables.
    Enforces the core financial invariants:
    1. Debits strictly equal credits per currency.
    2. Posted entries are append-only and immutable.
    3. Corrections occur exclusively through explicit reversing entries.
    """

    @classmethod
    async def get_next_entry_number(cls, db: AsyncSession, tenant_id: str) -> str:
        """Generates tenant-scoped sequential entry number e.g. JNL-2026-00001."""
        current_year = date.today().year
        stmt = (
            select(func.count(JournalEntry.id))
            .where(
                JournalEntry.tenant_id == tenant_id,
                JournalEntry.entry_number.like(f"JNL-{current_year}-%"),
            )
        )
        res = await db.execute(stmt)
        count = res.scalar() or 0
        return f"JNL-{current_year}-{count + 1:05d}"

    @classmethod
    async def create_and_post_journal(
        cls,
        db: AsyncSession,
        tenant_id: str,
        entry_date: date,
        narration: str,
        reference_type: str,
        reference_id: Optional[str],
        lines: List[LedgerLineCreate],
        user_id: Optional[str] = None,
        is_reversal: bool = False,
        reversed_entry_id: Optional[str] = None,
        commit: bool = True,
    ) -> JournalEntry:
        """
        Creates and posts a journal entry enforcing the double-entry invariant:
        sum(DEBITS) == sum(CREDITS).
        """
        if not lines or len(lines) < 2:
            raise UnbalancedJournalEntryError("A journal entry requires at least two lines (one debit and one credit).")

        # 1. Validate Debits == Credits
        total_debits = Decimal("0.00")
        total_credits = Decimal("0.00")

        for line in lines:
            if line.entry_type == "DEBIT":
                total_debits += line.amount
            elif line.entry_type == "CREDIT":
                total_credits += line.amount
            else:
                raise ValueError(f"Invalid entry type: {line.entry_type}")

        if total_debits != total_credits:
            raise UnbalancedJournalEntryError(
                f"Unbalanced journal entry: Debits (KES {total_debits:.2f}) != Credits (KES {total_credits:.2f}). "
                f"Net discrepancy: KES {abs(total_debits - total_credits):.2f}"
            )

        # 2. Resolve Chart of Accounts
        account_codes = {line.account_code for line in lines}
        coa_stmt = (
            select(ChartOfAccounts)
            .where(
                ChartOfAccounts.tenant_id == tenant_id,
                ChartOfAccounts.code.in_(account_codes),
            )
        )
        coa_res = await db.execute(coa_stmt)
        account_map = {acc.code: acc for acc in coa_res.scalars().all()}

        missing_codes = account_codes - set(account_map.keys())
        if missing_codes:
            raise ValueError(f"Accounts not found in Chart of Accounts: {missing_codes}")

        # 3. Create Journal Entry
        entry_number = await cls.get_next_entry_number(db, tenant_id)
        now_utc = datetime.now(timezone.utc)

        journal = JournalEntry(
            tenant_id=tenant_id,
            entry_number=entry_number,
            entry_date=entry_date,
            status="POSTED",
            narration=narration,
            reference_type=reference_type,
            reference_id=reference_id,
            is_reversal=is_reversal,
            reversed_entry_id=reversed_entry_id,
            posted_at=now_utc,
            posted_by=user_id,
        )
        db.add(journal)
        await db.flush()

        # 4. Create Ledger Lines
        for line in lines:
            account = account_map[line.account_code]
            ledger_line = LedgerEntry(
                tenant_id=tenant_id,
                journal_entry_id=journal.id,
                account_id=account.id,
                entry_type=line.entry_type,
                amount=line.amount,
                currency=account.currency,
                description=line.description or narration,
            )
            db.add(ledger_line)

        # 5. Audit Log
        await AuditService.log_event(
            db=db,
            action="JOURNAL_POSTED",
            resource_type="journal_entry",
            resource_id=journal.id,
            tenant_id=tenant_id,
            actor_email=user_id or "system",
            details={
                "entry_number": journal.entry_number,
                "narration": narration,
                "amount": str(total_debits),
                "lines_count": len(lines),
                "is_reversal": is_reversal,
            },
        )

        if commit:
            await db.commit()
            await db.refresh(journal)
        else:
            await db.flush()
        return journal

    @classmethod
    async def reverse_journal_entry(
        cls,
        db: AsyncSession,
        tenant_id: str,
        journal_entry_id: str,
        reason: str,
        user_id: Optional[str] = None,
        commit: bool = True,
    ) -> JournalEntry:
        """
        Reverses an existing posted journal entry:
        - Creates a new reversing entry with inverted debit/credits
        - Links back to the original entry ID
        - Marks original entry status as 'REVERSED'
        """
        stmt = (
            select(JournalEntry)
            .where(
                JournalEntry.id == journal_entry_id,
                JournalEntry.tenant_id == tenant_id,
            )
            .options(selectinload(JournalEntry.lines).selectinload(LedgerEntry.account))
        )
        res = await db.execute(stmt)
        original = res.scalar_one_or_none()
        if not original:
            raise ValueError(f"Journal entry {journal_entry_id} not found")

        if original.status == "REVERSED":
            raise ValueError(f"Journal entry {original.entry_number} has already been reversed")

        # Invert lines
        reversal_lines: List[LedgerLineCreate] = []
        for line in original.lines:
            inverted_type = "CREDIT" if line.entry_type == "DEBIT" else "DEBIT"
            reversal_lines.append(
                LedgerLineCreate(
                    account_code=line.account.code,
                    entry_type=inverted_type,
                    amount=line.amount,
                    description=f"Reversal of {original.entry_number}: {line.description or ''}",
                )
            )

        # Mark original as REVERSED
        original.status = "REVERSED"

        # Create reversing journal
        reversal_journal = await cls.create_and_post_journal(
            db=db,
            tenant_id=tenant_id,
            entry_date=date.today(),
            narration=f"Reversal of {original.entry_number}: {reason}",
            reference_type="REVERSAL",
            reference_id=original.id,
            lines=reversal_lines,
            user_id=user_id,
            is_reversal=True,
            reversed_entry_id=original.id,
            commit=commit,
        )

        return reversal_journal

    @classmethod
    async def post_adjusting_entry(
        cls,
        db: AsyncSession,
        tenant_id: str,
        narration: str,
        reference_id: Optional[str],
        lines: List[LedgerLineCreate],
        entry_date: Optional[date] = None,
        user_id: Optional[str] = None,
        commit: bool = True,
    ) -> JournalEntry:
        """Creates an immutable adjusting journal entry instead of modifying posted rows."""
        return await cls.create_and_post_journal(
            db=db,
            tenant_id=tenant_id,
            entry_date=entry_date or date.today(),
            narration=narration,
            reference_type="ADJUSTMENT",
            reference_id=reference_id,
            lines=lines,
            user_id=user_id,
            commit=commit,
        )

    @classmethod
    async def post_invoice_issuance(
        cls,
        db: AsyncSession,
        tenant_id: str,
        invoice: Invoice,
        user_id: Optional[str] = None,
        commit: bool = True,
    ) -> JournalEntry:
        """
        Automated posting when an invoice is issued:
        - Debit 1200 (Accounts Receivable): invoice.total_amount
        - Credit 4000 (Operating Revenue): invoice.subtotal
        - Credit 2100 (VAT Output Tax Payable): invoice.tax_amount (if > 0)
        """
        lines: List[LedgerLineCreate] = [
            LedgerLineCreate(
                account_code="1200",
                entry_type="DEBIT",
                amount=invoice.total_amount,
                description=f"Accounts Receivable: Invoice {invoice.invoice_number}",
            ),
            LedgerLineCreate(
                account_code="4000",
                entry_type="CREDIT",
                amount=invoice.subtotal,
                description=f"Operating Revenue: Invoice {invoice.invoice_number}",
            ),
        ]

        if invoice.tax_amount > Decimal("0.00"):
            lines.append(
                LedgerLineCreate(
                    account_code="2100",
                    entry_type="CREDIT",
                    amount=invoice.tax_amount,
                    description=f"VAT Output Tax (16%): Invoice {invoice.invoice_number}",
                )
            )

        return await cls.create_and_post_journal(
            db=db,
            tenant_id=tenant_id,
            entry_date=invoice.issue_date,
            narration=f"Issuance of Tax Invoice {invoice.invoice_number}",
            reference_type="INVOICE_ISSUE",
            reference_id=invoice.id,
            lines=lines,
            user_id=user_id,
            commit=commit,
        )

    @classmethod
    async def post_payment_receipt(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment: Payment,
        user_id: Optional[str] = None,
        commit: bool = True,
    ) -> JournalEntry:
        """
        Automated posting upon receipt and reconciliation of payment:
        - Debit Clearing Account (1010 M-PESA Clearing or 1020 Bank): payment.amount
        - Credit 1200 (Accounts Receivable): payment.allocated_amount
        - Credit 2110 (Customer Overpayment Credit): payment.unallocated_amount (if overpaid)
        """
        clearing_account = "1010" if payment.provider in ("TUMA", "TUMA_MPESA", "DARAJA") else "1020"

        lines: List[LedgerLineCreate] = [
            LedgerLineCreate(
                account_code=clearing_account,
                entry_type="DEBIT",
                amount=payment.amount,
                description=f"Payment received via {payment.provider} ({payment.provider_reference})",
            ),
        ]

        if payment.allocated_amount > Decimal("0.00"):
            lines.append(
                LedgerLineCreate(
                    account_code="1200",
                    entry_type="CREDIT",
                    amount=payment.allocated_amount,
                    description=f"Settlement of Accounts Receivable: {payment.provider_reference}",
                )
            )

        if payment.unallocated_amount > Decimal("0.00"):
            lines.append(
                LedgerLineCreate(
                    account_code="2110",
                    entry_type="CREDIT",
                    amount=payment.unallocated_amount,
                    description=f"Customer Overpayment Credit Liability: {payment.provider_reference}",
                )
            )

        return await cls.create_and_post_journal(
            db=db,
            tenant_id=tenant_id,
            entry_date=payment.payment_date.date() if isinstance(payment.payment_date, datetime) else payment.payment_date,
            narration=f"Receipt of Payment {payment.provider_reference} (KES {payment.amount:.2f})",
            reference_type="PAYMENT_RECEIPT",
            reference_id=payment.id,
            lines=lines,
            user_id=user_id,
            commit=commit,
        )

    @classmethod
    async def post_reconciliation_allocations(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment: Payment,
        invoice_allocations: List[Tuple[Invoice, Decimal]],
        reference_id: str,
        reference_type: str = "RECONCILIATION_MATCH",
        overpayment_credited: Decimal = Decimal("0.00"),
        user_id: Optional[str] = None,
        commit: bool = False,
    ) -> Optional[JournalEntry]:
        """
        Posts balanced double-entry ledger lines inside the caller's DB transaction
        for single or split payment-to-invoice allocations (including overpayment 2110).
        If an earlier Tuma webhook clearing journal already posted DR 1010 / CR 1200
        for payment.provider_reference, creates an adjusting reclassification for
        any overpayment rather than mutating or double-posting.
        """
        prior_stmt = (
            select(JournalEntry)
            .where(
                JournalEntry.tenant_id == tenant_id,
                JournalEntry.reference_type == "PAYMENT",
                JournalEntry.reference_id == payment.provider_reference,
                JournalEntry.status == "POSTED",
            )
            .order_by(JournalEntry.created_at.desc())
            .limit(1)
        )
        prior_journal = (await db.execute(prior_stmt)).scalar_one_or_none()

        entry_date = (
            payment.payment_date.date()
            if isinstance(payment.payment_date, datetime)
            else payment.payment_date
        )
        inv_labels = ", ".join(inv.invoice_number for inv, _ in invoice_allocations[:3])
        if len(invoice_allocations) > 3:
            inv_labels = f"{inv_labels} (+{len(invoice_allocations) - 3} more)"

        if prior_journal:
            if overpayment_credited > Decimal("0.00"):
                return await cls.create_and_post_journal(
                    db=db,
                    tenant_id=tenant_id,
                    entry_date=entry_date,
                    narration=(
                        f"Overpayment credit reclassification for {inv_labels} "
                        f"({payment.provider_reference})"
                    ),
                    reference_type="OVERPAYMENT_ADJUSTMENT",
                    reference_id=reference_id,
                    lines=[
                        LedgerLineCreate(
                            account_code="1200",
                            entry_type="DEBIT",
                            amount=overpayment_credited,
                            description=f"Reclassify unapplied receipt from AR ({prior_journal.entry_number})",
                        ),
                        LedgerLineCreate(
                            account_code="2110",
                            entry_type="CREDIT",
                            amount=overpayment_credited,
                            description=f"Customer overpayment credit liability ({payment.provider_reference})",
                        ),
                    ],
                    user_id=user_id,
                    commit=commit,
                )
            return prior_journal

        clearing_account = (
            "1010" if payment.provider in ("TUMA", "TUMA_MPESA", "DARAJA") else "1020"
        )
        total_allocated = sum((amt for _, amt in invoice_allocations), Decimal("0.00"))
        total_debit = total_allocated + overpayment_credited
        if total_debit <= Decimal("0.00"):
            return None

        lines: List[LedgerLineCreate] = [
            LedgerLineCreate(
                account_code=clearing_account,
                entry_type="DEBIT",
                amount=total_debit,
                description=f"Reconciled receipt via {payment.provider} ({payment.provider_reference})",
            ),
        ]
        for inv, alloc_amt in invoice_allocations:
            if alloc_amt > Decimal("0.00"):
                lines.append(
                    LedgerLineCreate(
                        account_code="1200",
                        entry_type="CREDIT",
                        amount=alloc_amt,
                        description=f"Settlement of {inv.invoice_number} ({payment.provider_reference})",
                    )
                )
        if overpayment_credited > Decimal("0.00"):
            lines.append(
                LedgerLineCreate(
                    account_code="2110",
                    entry_type="CREDIT",
                    amount=overpayment_credited,
                    description=f"Customer overpayment credit liability ({payment.provider_reference})",
                )
            )

        return await cls.create_and_post_journal(
            db=db,
            tenant_id=tenant_id,
            entry_date=entry_date,
            narration=f"Reconciliation allocation {inv_labels} ({payment.provider_reference})",
            reference_type=reference_type,
            reference_id=reference_id,
            lines=lines,
            user_id=user_id,
            commit=commit,
        )

    @classmethod
    async def post_reconciliation_allocation(
        cls,
        db: AsyncSession,
        tenant_id: str,
        payment: Payment,
        invoice: Invoice,
        match_id: str,
        allocation_amount: Decimal,
        overpayment_credited: Decimal = Decimal("0.00"),
        user_id: Optional[str] = None,
        commit: bool = False,
    ) -> Optional[JournalEntry]:
        """Single-invoice convenience wrapper around post_reconciliation_allocations."""
        return await cls.post_reconciliation_allocations(
            db=db,
            tenant_id=tenant_id,
            payment=payment,
            invoice_allocations=[(invoice, allocation_amount)],
            reference_id=match_id,
            reference_type="RECONCILIATION_MATCH",
            overpayment_credited=overpayment_credited,
            user_id=user_id,
            commit=commit,
        )

    @classmethod
    async def generate_trial_balance(
        cls,
        db: AsyncSession,
        tenant_id: str,
        as_of_date: Optional[date] = None,
    ) -> TrialBalanceResponse:
        """
        Generates the standard Double-Entry Trial Balance report.
        Verifies that sum(all Debits) == sum(all Credits) across the general ledger.
        """
        target_date = as_of_date or date.today()

        # Fetch all accounts
        coa_stmt = (
            select(ChartOfAccounts)
            .where(ChartOfAccounts.tenant_id == tenant_id, ChartOfAccounts.is_active == True)
            .order_by(ChartOfAccounts.code.asc())
        )
        coa_res = await db.execute(coa_stmt)
        accounts = coa_res.scalars().all()

        account_lines: List[TrialBalanceAccountLine] = []
        total_debits = Decimal("0.00")
        total_credits = Decimal("0.00")

        for acc in accounts:
            stmt = (
                select(
                    func.coalesce(func.sum(case((LedgerEntry.entry_type == "DEBIT", LedgerEntry.amount), else_=Decimal("0.00"))), Decimal("0.00")),
                    func.coalesce(func.sum(case((LedgerEntry.entry_type == "CREDIT", LedgerEntry.amount), else_=Decimal("0.00"))), Decimal("0.00")),
                )
                .join(JournalEntry, LedgerEntry.journal_entry_id == JournalEntry.id)
                .where(
                    LedgerEntry.tenant_id == tenant_id,
                    LedgerEntry.account_id == acc.id,
                    JournalEntry.status == "POSTED",
                    JournalEntry.entry_date <= target_date,
                )
            )
            res = await db.execute(stmt)
            debits, credits = res.one()
            debits = Decimal(str(debits))
            credits = Decimal(str(credits))

            if debits > Decimal("0.00") or credits > Decimal("0.00"):
                if acc.account_type in ("ASSET", "EXPENSE"):
                    net_balance = debits - credits
                else:
                    net_balance = credits - debits

                account_lines.append(
                    TrialBalanceAccountLine(
                        account_code=acc.code,
                        account_name=acc.name,
                        account_type=acc.account_type,
                        total_debits=debits,
                        total_credits=credits,
                        net_balance=net_balance,
                    )
                )
                total_debits += debits
                total_credits += credits

        return TrialBalanceResponse(
            tenant_id=tenant_id,
            as_of_date=target_date,
            accounts=account_lines,
            total_debits=total_debits,
            total_credits=total_credits,
            is_balanced=(total_debits == total_credits),
        )
