"""
Phase 3 tests: Deterministic + fuzzy matching pipeline, tenant thresholds,
SUGGESTED -> one-click approval, duplicates/partial/overpayment/late/unmatched edge cases,
atomic balanced double-entry ledger posting, immutability guards, optimistic locking
concurrency protection, bank CSV matching, EOD settlement drift detection, metrics,
and cross-tenant isolation.
"""

import asyncio
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm.exc import StaleDataError

from app.automation.queue_service import JobQueueService
from app.core.database import Base
from app.models.accounting import ChartOfAccounts, JournalEntry, LedgerEntry
from app.models.audit import AuditLog
from app.models.automation import AutomationRule
from app.models.banking import BankAccount, BankTransaction
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.notifications import Notification
from app.models.payments import Payment, PaymentAllocation
from app.models.reconciliation import (
    ReconciliationException,
    ReconciliationMatch,
)
from app.models.tenants import Tenant
from app.models.tuma import Collection
from app.schemas.accounting import LedgerLineCreate
from app.services.auth_service import AuthService
from app.services.posting_service import (
    ImmutableLedgerError,
    PostingService,
    UnbalancedJournalEntryError,
)
from app.services.reconciliation_service import ReconciliationService


@pytest.mark.asyncio
async def test_priority_extraction_phone_normalization_and_fuzzy_threshold_workflow(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tenant_id = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    today = date.today()
    await JobQueueService.ensure_tenant_defaults(db_session, tenant_id)

    # Customer with +254 phone and account_number
    cust = Customer(
        tenant_id=tenant_id,
        name="Kileleshwa Hardware Ltd",
        email="billing@kileleshwa.co.ke",
        phone="+254712345678",
        account_number="CUST-KIL-88",
        credit_balance=Decimal("0.00"),
        currency="KES",
    )
    db_session.add(cust)
    await db_session.flush()

    inv_narrative = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-NAR01",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("4200.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("4200.00"),
        status="ISSUED_INTERNAL",
    )
    inv_acct = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-ACT02",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("6300.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("6300.00"),
        status="ISSUED_INTERNAL",
    )
    inv_phone = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-PHN03",
        issue_date=today - timedelta(days=5),
        due_date=today + timedelta(days=10),
        total_amount=Decimal("7100.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("7100.00"),
        status="ISSUED_INTERNAL",
    )
    inv_fuzzy = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-FUZ04",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("9000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("9000.00"),
        status="ISSUED_INTERNAL",
    )
    db_session.add_all([inv_narrative, inv_acct, inv_phone, inv_fuzzy])
    await db_session.flush()

    # Payment 1: Narrative contains invoice number inside metadata
    p_narrative = Payment(
        tenant_id=tenant_id,
        provider="BANK",
        provider_reference="EQ-NAR-001",
        status="SUCCEEDED",
        amount=Decimal("4200.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("4200.00"),
        metadata_json={"narrative": "RTGS Settlement for INV-2026-NAR01 Thank you"},
    )
    # Payment 2: Quotes customer account_number in account_reference
    p_acct = Payment(
        tenant_id=tenant_id,
        provider="TUMA",
        provider_reference="UAB9ACT002",
        account_reference="CUST-KIL-88",
        status="SUCCEEDED",
        amount=Decimal("6300.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("6300.00"),
    )
    # Payment 3: Uses 0712345678 local format matching +254712345678 on customer + exact balance
    p_phone = Payment(
        tenant_id=tenant_id,
        provider="DARAJA",
        provider_reference="UAB9PHN003",
        sender_phone="0712345678",
        status="SUCCEEDED",
        amount=Decimal("7100.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("7100.00"),
    )
    # Payment 4: Partial amount 5,000 + local phone 0712345678 + no invoice ref -> Fuzzy SUGGESTED (< 0.90)
    p_fuzzy = Payment(
        tenant_id=tenant_id,
        provider="DARAJA",
        provider_reference="UAB9FUZ004",
        sender_phone="0712345678",
        sender_name="Kileleshwa Hardware",
        status="SUCCEEDED",
        amount=Decimal("5000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("5000.00"),
    )
    db_session.add_all([p_narrative, p_acct, p_phone, p_fuzzy])
    await db_session.commit()

    run = await ReconciliationService.run_reconciliation(db_session, tenant_id, run_type="AUTOMATIC")
    assert run.status == "COMPLETED"
    assert run.matched_count == 3

    # Verify extracted narrative, account_number, and phone matches + ledger entries
    m_nar = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_narrative.id))
    ).scalar_one()
    assert m_nar.invoice_id == inv_narrative.id
    assert m_nar.rule_applied == "R2_EXACT_INVOICE_REF"
    assert m_nar.journal_entry_id is not None

    m_act = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_acct.id))
    ).scalar_one()
    assert m_act.invoice_id == inv_acct.id
    assert m_act.rule_applied == "R2_ACCOUNT_NUMBER_MATCH"
    assert m_act.journal_entry_id is not None

    m_phn = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_phone.id))
    ).scalar_one()
    assert m_phn.invoice_id == inv_phone.id
    assert m_phn.rule_applied == "R3_EXACT_AMOUNT_CUSTOMER"
    assert m_phn.journal_entry_id is not None

    # Verify Fuzzy payment created SUGGESTED exception (not auto-allocated!)
    suggested_res = await client.get("/api/v1/reconciliation/exceptions?status_filter=SUGGESTED", headers=headers)
    assert suggested_res.status_code == 200
    suggested_list = suggested_res.json()
    assert len(suggested_list) == 1
    sugg = suggested_list[0]
    assert sugg["reason"] == "SUGGESTED_MATCH"
    assert sugg["outcome"] == "SUGGESTED"
    assert sugg["suggested_invoice_id"] == inv_fuzzy.id
    assert sugg["suggested_rule"] == "R5_FUZZY_MATCH"
    assert Decimal(str(sugg["confidence_score"])) >= Decimal("0.55")
    assert Decimal(str(sugg["confidence_score"])) < Decimal("0.90")

    await db_session.refresh(inv_fuzzy)
    assert inv_fuzzy.balance_due == Decimal("9000.00")

    # Approve suggestion in one click
    approve_res = await client.post(
        f"/api/v1/reconciliation/exceptions/{sugg['id']}/approve-suggested",
        headers=headers,
        json={"notes": "Verified Kileleshwa partial via phone call"},
    )
    assert approve_res.status_code == 200, approve_res.text
    assert approve_res.json()["status"] == "RESOLVED"

    await db_session.refresh(inv_fuzzy)
    await db_session.refresh(p_fuzzy)
    assert inv_fuzzy.status == "PARTIALLY_PAID"
    assert inv_fuzzy.paid_amount == Decimal("5000.00")
    assert inv_fuzzy.balance_due == Decimal("4000.00")
    assert p_fuzzy.allocated_amount == Decimal("5000.00")

    # Lower threshold rule -> verify remaining 4000 fuzzy payment auto-matches when above custom threshold
    rule = (
        await db_session.execute(
            select(AutomationRule).where(
                AutomationRule.tenant_id == tenant_id,
                AutomationRule.rule_key == "auto_reconciliation",
            )
        )
    ).scalar_one()
    rule.config_json = {"date_window_days": 3, "auto_match_threshold": 0.65}
    p_fuzzy_rem = Payment(
        tenant_id=tenant_id,
        provider="DARAJA",
        provider_reference="UAB9FUZ005",
        sender_phone="0712345678",
        sender_name="Kileleshwa Hardware",
        status="SUCCEEDED",
        amount=Decimal("2500.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("2500.00"),
    )
    db_session.add(p_fuzzy_rem)
    await db_session.commit()

    run2 = await ReconciliationService.run_reconciliation(db_session, tenant_id)
    assert run2.matched_count == 1
    m_rem = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_fuzzy_rem.id))
    ).scalar_one()
    assert m_rem.rule_applied == "R5_FUZZY_MATCH"
    assert m_rem.outcome == "MATCHED"

    # Trial balance must remain strictly balanced across all allocations
    tb = await PostingService.generate_trial_balance(db_session, tenant_id)
    assert tb.is_balanced is True
    assert tb.total_debits == tb.total_credits


@pytest.mark.asyncio
async def test_edge_cases_duplicates_overpayment_late_payment_and_unmatched(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tenant_id = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    today = date.today()

    cust = Customer(
        tenant_id=tenant_id,
        name="Eldoret Agro Supplies",
        email="accounts@eldoretagro.co.ke",
        phone="254720112233",
        credit_balance=Decimal("0.00"),
        currency="KES",
    )
    db_session.add(cust)
    await db_session.flush()

    # Overdue invoice (due 12 days ago) for late payment test
    inv_overdue = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-LATE01",
        issue_date=today - timedelta(days=42),
        due_date=today - timedelta(days=12),
        total_amount=Decimal("5000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("5000.00"),
        status="OVERDUE",
    )
    # Invoice for overpayment test (5,000 invoice, 7,500 payment -> 2,500 credit + 2110 GL liability)
    inv_over = Invoice(
        tenant_id=tenant_id,
        customer_id=cust.id,
        invoice_number="INV-2026-OVP02",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("5000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("5000.00"),
        status="ISSUED_INTERNAL",
    )
    db_session.add_all([inv_overdue, inv_over])
    await db_session.flush()

    p_late = Payment(
        tenant_id=tenant_id,
        provider="DARAJA",
        provider_reference="UAB9LATE1",
        account_reference="INV-2026-LATE01",
        status="SUCCEEDED",
        amount=Decimal("5000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("5000.00"),
        payment_date=datetime.now(timezone.utc),
    )
    p_over = Payment(
        tenant_id=tenant_id,
        customer_id=cust.id,
        provider="TUMA",
        provider_reference="UAB9OVP2",
        account_reference="INV-2026-OVP02",
        status="SUCCEEDED",
        amount=Decimal("7500.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("7500.00"),
        payment_date=datetime.now(timezone.utc),
    )
    p_unmatched = Payment(
        tenant_id=tenant_id,
        provider="DARAJA",
        provider_reference="UAB9WRONG9",
        account_reference="TOTALLY-WRONG-REF",
        status="SUCCEEDED",
        amount=Decimal("1337.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("1337.00"),
    )
    db_session.add_all([p_late, p_over, p_unmatched])
    await db_session.commit()

    run1 = await ReconciliationService.run_reconciliation(db_session, tenant_id)
    assert run1.matched_count == 2
    assert run1.exception_count == 1

    # Verify late payment tagged accurately
    m_late = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_late.id))
    ).scalar_one()
    assert m_late.is_late_payment is True
    assert m_late.match_reasons["late_days"] >= 11

    # Verify overpayment credited customer & balanced 2110 liability line
    await db_session.refresh(cust)
    assert cust.credit_balance == Decimal("2500.00")
    m_over = (
        await db_session.execute(select(ReconciliationMatch).where(ReconciliationMatch.payment_id == p_over.id))
    ).scalar_one()
    ovp_lines = list(
        (
            await db_session.execute(
                select(LedgerEntry).where(LedgerEntry.journal_entry_id == m_over.journal_entry_id)
            )
        ).scalars().all()
    )
    assert sum(l.amount for l in ovp_lines if l.entry_type == "DEBIT") == Decimal("7500.00")
    assert sum(l.amount for l in ovp_lines if l.entry_type == "CREDIT") == Decimal("7500.00")
    coa_2110 = (
        await db_session.execute(
            select(ChartOfAccounts).where(
                ChartOfAccounts.tenant_id == tenant_id,
                ChartOfAccounts.code == "2110",
            )
        )
    ).scalar_one()
    assert any(l.account_id == coa_2110.id and l.amount == Decimal("2500.00") for l in ovp_lines)

    # Duplicate payment attempts:
    # 1) Same receipt reference under BANK provider
    p_dup_ref = Payment(
        tenant_id=tenant_id,
        provider="BANK",
        provider_reference="UAB9LATE1",
        status="SUCCEEDED",
        amount=Decimal("5000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("5000.00"),
    )
    # 2) Duplicate burst within 60m for already-settled invoice
    p_dup_burst = Payment(
        tenant_id=tenant_id,
        customer_id=cust.id,
        provider="DARAJA",
        provider_reference="UAB9OVP2_RETRY",
        account_reference="INV-2026-OVP02",
        status="SUCCEEDED",
        amount=Decimal("7500.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("7500.00"),
        payment_date=datetime.now(timezone.utc),
    )
    db_session.add_all([p_dup_ref, p_dup_burst])
    await db_session.commit()

    run2 = await ReconciliationService.run_reconciliation(db_session, tenant_id)
    assert run2.matched_count == 0
    # Overpaid p_over is NOT re-queued as an exception, p_unmatched updates in place cleanly, + 2 duplicates
    dup_exs = list(
        (
            await db_session.execute(
                select(ReconciliationException).where(
                    ReconciliationException.tenant_id == tenant_id,
                    ReconciliationException.reason == "DUPLICATE_PAYMENT",
                )
            )
        ).scalars().all()
    )
    assert len(dup_exs) == 2

    unmatched_exs = list(
        (
            await db_session.execute(
                select(ReconciliationException).where(
                    ReconciliationException.tenant_id == tenant_id,
                    ReconciliationException.payment_id == p_unmatched.id,
                )
            )
        ).scalars().all()
    )
    assert len(unmatched_exs) == 1  # deduplicated across runs

    # Check observability metrics API
    metrics_res = await client.get("/api/v1/reconciliation/metrics", headers=headers)
    assert metrics_res.status_code == 200
    metrics = metrics_res.json()
    assert metrics["auto_matched_count"] == 2
    assert metrics["open_exceptions_count"] == 3
    assert metrics["ledger_balanced"] is True
    assert metrics["avg_time_to_match_seconds"] is not None


@pytest.mark.asyncio
async def test_ledger_immutability_constraints_and_adjusting_entries(
    db_session: AsyncSession,
    tenant_a: dict,
):
    tenant_id = tenant_a["tenant"].id

    journal = await PostingService.create_and_post_journal(
        db=db_session,
        tenant_id=tenant_id,
        entry_date=date.today(),
        narration="Initial posted receipt",
        reference_type="MANUAL",
        reference_id="IMMUT-01",
        lines=[
            LedgerLineCreate(account_code="1010", entry_type="DEBIT", amount=Decimal("2000.00")),
            LedgerLineCreate(account_code="1200", entry_type="CREDIT", amount=Decimal("2000.00")),
        ],
    )
    journal_id = str(journal.id)

    line = (
        await db_session.execute(
            select(LedgerEntry).where(LedgerEntry.journal_entry_id == journal_id).limit(1)
        )
    ).scalar_one()

    # 1. Mutating posted LedgerEntry must fail closed
    line.amount = Decimal("9999.00")
    with pytest.raises(ImmutableLedgerError):
        await db_session.flush()
    await db_session.rollback()

    # 2. Mutating posted JournalEntry narration must fail closed
    journal_fresh = (
        await db_session.execute(select(JournalEntry).where(JournalEntry.id == journal_id))
    ).scalar_one()
    journal_fresh.narration = "Tampered narration"
    with pytest.raises(ImmutableLedgerError):
        await db_session.flush()
    await db_session.rollback()

    # 3. Deleting posted JournalEntry must fail closed
    journal_del = (
        await db_session.execute(select(JournalEntry).where(JournalEntry.id == journal_id))
    ).scalar_one()
    await db_session.delete(journal_del)
    with pytest.raises(ImmutableLedgerError):
        await db_session.flush()
    await db_session.rollback()

    # 4. Raw ORM commit of unbalanced POSTED journal (bypassing PostingService) must fail closed
    coa_1010 = (
        await db_session.execute(
            select(ChartOfAccounts).where(
                ChartOfAccounts.tenant_id == tenant_id, ChartOfAccounts.code == "1010"
            )
        )
    ).scalar_one()
    coa_1200 = (
        await db_session.execute(
            select(ChartOfAccounts).where(
                ChartOfAccounts.tenant_id == tenant_id, ChartOfAccounts.code == "1200"
            )
        )
    ).scalar_one()

    bad_j = JournalEntry(
        tenant_id=tenant_id,
        entry_number="JNL-RAW-BAD-01",
        entry_date=date.today(),
        status="POSTED",
        narration="Unbalanced bypass attempt",
        reference_type="MANUAL",
    )
    db_session.add(bad_j)
    await db_session.flush()
    db_session.add_all([
        LedgerEntry(
            tenant_id=tenant_id,
            journal_entry_id=bad_j.id,
            account_id=coa_1010.id,
            entry_type="DEBIT",
            amount=Decimal("500.00"),
            currency="KES",
        ),
        LedgerEntry(
            tenant_id=tenant_id,
            journal_entry_id=bad_j.id,
            account_id=coa_1200.id,
            entry_type="CREDIT",
            amount=Decimal("400.00"),
            currency="KES",
        ),
    ])
    with pytest.raises(UnbalancedJournalEntryError):
        await db_session.commit()
    await db_session.rollback()

    # 5. Adjusting entry works cleanly & keeps Trial Balance intact
    adj = await PostingService.post_adjusting_entry(
        db=db_session,
        tenant_id=tenant_id,
        narration="Bank fee adjustment on IMMUT-01",
        reference_id=journal_id,
        lines=[
            LedgerLineCreate(account_code="6100", entry_type="DEBIT", amount=Decimal("50.00")),
            LedgerLineCreate(account_code="1010", entry_type="CREDIT", amount=Decimal("50.00")),
        ],
    )
    assert adj.status == "POSTED"
    tb = await PostingService.generate_trial_balance(db_session, tenant_id)
    assert tb.is_balanced is True


@pytest.mark.asyncio
async def test_concurrent_reconciliation_workers_and_optimistic_locking(tmp_path):
    """
    Verifies both deterministic optimistic-locking conflict detection (StaleDataError)
    and parallel asyncio worker runs against a shared file-backed database.
    """
    db_file = tmp_path / "phase3_concurrent_recon.db"
    engine = create_async_engine(f"sqlite+aiosqlite:///{db_file.as_posix()}", future=True)
    session_factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    tenant_id = ""
    pay_id = ""
    inv_id = ""
    cust_id = ""

    async with session_factory() as setup_db:
        tenant = Tenant(
            name="Concurrency Co Ltd",
            email="ops@concurrency.co.ke",
            currency="KES",
            is_active=True,
        )
        setup_db.add(tenant)
        await setup_db.flush()
        tenant_id = tenant.id
        await AuthService.seed_tenant_defaults(setup_db, tenant_id)

        cust = Customer(
            tenant_id=tenant_id,
            name="Concurrent Payer",
            phone="254700999888",
            currency="KES",
        )
        setup_db.add(cust)
        await setup_db.flush()
        cust_id = cust.id

        inv = Invoice(
            tenant_id=tenant_id,
            customer_id=cust.id,
            invoice_number="INV-CONC-001",
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=7),
            total_amount=Decimal("10000.00"),
            paid_amount=Decimal("0.00"),
            balance_due=Decimal("10000.00"),
            status="ISSUED_INTERNAL",
        )
        pay = Payment(
            tenant_id=tenant_id,
            customer_id=cust.id,
            provider="DARAJA",
            provider_reference="UAB9CONC01",
            account_reference="INV-CONC-001",
            status="SUCCEEDED",
            amount=Decimal("10000.00"),
            allocated_amount=Decimal("0.00"),
            unallocated_amount=Decimal("10000.00"),
        )
        setup_db.add_all([inv, pay])
        await setup_db.commit()
        inv_id = inv.id
        pay_id = pay.id

    # 1. Explicit stale version race across two sessions holding version=1 snapshots
    async with session_factory() as s1, session_factory() as s2:
        p1 = (await s1.execute(select(Payment).where(Payment.id == pay_id))).scalar_one()
        i1 = (await s1.execute(select(Invoice).where(Invoice.id == inv_id))).scalar_one()
        c1 = (await s1.execute(select(Customer).where(Customer.id == cust_id))).scalar_one()

        p2 = (await s2.execute(select(Payment).where(Payment.id == pay_id))).scalar_one()
        i2 = (await s2.execute(select(Invoice).where(Invoice.id == inv_id))).scalar_one()
        c2 = (await s2.execute(select(Customer).where(Customer.id == cust_id))).scalar_one()

        # Worker 1 commits first
        await ReconciliationService._execute_allocation(
            db=s1,
            run=None,
            payment=p1,
            invoice=i1,
            customer=c1,
            rule_applied="R2_EXACT_INVOICE_REF",
            confidence="HIGH",
        )
        await s1.commit()

        # Worker 2 holds stale version=1 -> optimistic lock MUST block double-allocation
        with pytest.raises(StaleDataError):
            await ReconciliationService._execute_allocation(
                db=s2,
                run=None,
                payment=p2,
                invoice=i2,
                customer=c2,
                rule_applied="R2_EXACT_INVOICE_REF",
                confidence="HIGH",
            )
            await s2.flush()
        await s2.rollback()

    # 2. Seed second unallocated payment and launch two parallel workers via asyncio.gather
    async with session_factory() as setup2:
        inv2 = Invoice(
            tenant_id=tenant_id,
            customer_id=cust_id,
            invoice_number="INV-CONC-002",
            issue_date=date.today(),
            due_date=date.today() + timedelta(days=7),
            total_amount=Decimal("6000.00"),
            paid_amount=Decimal("0.00"),
            balance_due=Decimal("6000.00"),
            status="ISSUED_INTERNAL",
        )
        pay2 = Payment(
            tenant_id=tenant_id,
            customer_id=cust_id,
            provider="DARAJA",
            provider_reference="UAB9CONC02",
            account_reference="INV-CONC-002",
            status="SUCCEEDED",
            amount=Decimal("6000.00"),
            allocated_amount=Decimal("0.00"),
            unallocated_amount=Decimal("6000.00"),
        )
        setup2.add_all([inv2, pay2])
        await setup2.commit()

    async def _worker_run():
        async with session_factory() as worker_db:
            return await ReconciliationService.run_reconciliation(
                db=worker_db,
                tenant_id=tenant_id,
                run_type="AUTOMATIC",
            )

    r_a, r_b = await asyncio.gather(_worker_run(), _worker_run())
    assert r_a.status == "COMPLETED"
    assert r_b.status == "COMPLETED"
    assert (r_a.matched_count + r_b.matched_count) == 1

    async with session_factory() as verify_db:
        allocs = list((await verify_db.execute(select(PaymentAllocation))).scalars().all())
        assert len(allocs) == 2  # exactly 1 for INV-CONC-001 and 1 for INV-CONC-002
        tb = await PostingService.generate_trial_balance(verify_db, tenant_id)
        assert tb.is_balanced is True
        assert tb.total_debits == Decimal("16000.00")

    await engine.dispose()


@pytest.mark.asyncio
async def test_bank_tx_matching_eod_drift_detection_and_tenant_isolation(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    tid_a = tenant_a["tenant"].id
    tid_b = tenant_b["tenant"].id
    headers_a = tenant_a["headers"]
    headers_b = tenant_b["headers"]
    today_utc = datetime.now(timezone.utc).date()

    # Create bank account + un-reconciled bank deposit matching settled payment
    acct = BankAccount(
        tenant_id=tid_a,
        bank_name="KCB Bank",
        account_number="1100223344",
        account_name="Main Collections",
        currency="KES",
        current_balance=Decimal("3000.00"),
    )
    db_session.add(acct)
    await db_session.flush()

    cust_a = Customer(tenant_id=tid_a, name="Kisii Traders", phone="254733445566")
    db_session.add(cust_a)
    await db_session.flush()

    inv_a = Invoice(
        tenant_id=tid_a,
        customer_id=cust_a.id,
        invoice_number="INV-EOD-001",
        issue_date=today_utc,
        due_date=today_utc + timedelta(days=10),
        total_amount=Decimal("3000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("3000.00"),
        status="ISSUED_INTERNAL",
    )
    pay_a = Payment(
        tenant_id=tid_a,
        customer_id=cust_a.id,
        provider="DARAJA",
        provider_reference="UAB9EOD001",
        account_reference="INV-EOD-001",
        status="SUCCEEDED",
        amount=Decimal("3000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("3000.00"),
        payment_date=datetime.now(timezone.utc),
    )
    btx_a = BankTransaction(
        tenant_id=tid_a,
        bank_account_id=acct.id,
        transaction_date=today_utc,
        reference="UAB9EOD001",
        description="Settlement ref UAB9EOD001",
        transaction_type="CREDIT",
        amount=Decimal("3000.00"),
        currency="KES",
        row_hash="hash_eod_001",
        is_reconciled=False,
    )
    db_session.add_all([inv_a, pay_a, btx_a])
    await db_session.commit()

    # Run reconciliation -> allocates invoice AND links BankTransaction -> balanced EOD!
    run = await ReconciliationService.run_reconciliation(db_session, tid_a)
    assert run.matched_count == 2  # 1 invoice allocation + 1 bank tx link

    await db_session.refresh(btx_a)
    assert btx_a.is_reconciled is True
    assert btx_a.matched_payment_id == pay_a.id

    eod_ok_res = await client.post(
        f"/api/v1/reconciliation/eod-settlement?target_date={today_utc.isoformat()}",
        headers=headers_a,
    )
    assert eod_ok_res.status_code == 200
    assert eod_ok_res.json()["drift_detected"] is False
    assert eod_ok_res.json()["trial_balance_ok"] is True

    # Now introduce settlement drift (cleared Collection with no ledger posting / payment)
    drift_coll = Collection(
        tenant_id=tid_a,
        source_transaction_id="DRIFT-TUMA-999",
        channel="TUMA_STK",
        amount=Decimal("1500.00"),
        currency="KES",
        reference="DRIFT-01",
        status="CLEARED",
        ledger_entry_id=None,
    )
    db_session.add(drift_coll)
    await db_session.commit()

    # Trigger via native automation job reconciliation.eod_settlement
    eod_job, _ = await JobQueueService.enqueue_job(
        db=db_session,
        job_type="reconciliation.eod_settlement",
        payload={"target_date": today_utc.isoformat()},
        tenant_id=tid_a,
    )
    tick_out = await JobQueueService.tick(db=db_session, trigger_source="MANUAL_TEST", tenant_id=tid_a)
    assert tick_out["succeeded"] >= 1
    await db_session.refresh(eod_job)
    assert eod_job.last_result["drift_detected"] is True

    drift_ex = (
        await db_session.execute(
            select(ReconciliationException).where(
                ReconciliationException.tenant_id == tid_a,
                ReconciliationException.reason == "SETTLEMENT_DRIFT",
            )
        )
    ).scalar_one_or_none()
    assert drift_ex is not None

    alert = (
        await db_session.execute(
            select(Notification).where(
                Notification.tenant_id == tid_a,
                Notification.subject.like("Settlement Drift Detected%"),
            )
        )
    ).scalar_one_or_none()
    assert alert is not None

    drift_audit = (
        await db_session.execute(
            select(AuditLog).where(
                AuditLog.tenant_id == tid_a,
                AuditLog.action == "EOD_SETTLEMENT_DRIFT_DETECTED",
            )
        )
    ).scalar_one_or_none()
    assert drift_audit is not None

    # Tenant B isolation: zero visibility into Tenant A metrics or exceptions
    metrics_b = await client.get("/api/v1/reconciliation/metrics", headers=headers_b)
    assert metrics_b.status_code == 200
    assert metrics_b.json()["total_settled_payments"] == 0
    assert metrics_b.json()["open_exceptions_count"] == 0

    ex_b = await client.get("/api/v1/reconciliation/exceptions?status_filter=ALL", headers=headers_b)
    assert ex_b.status_code == 200
    assert ex_b.json() == []
