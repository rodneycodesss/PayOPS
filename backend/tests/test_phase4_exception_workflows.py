"""
Phase 4 tests: Hydrated exception queue, bulk approval of suggested matches,
atomic split payment allocations with ledger posting & credit remainder,
notes, reconciliation audit trail endpoint, and tenant isolation.
"""

from datetime import date, timedelta
from decimal import Decimal
import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.accounting import ChartOfAccounts, JournalEntry, LedgerEntry
from app.models.customers import Customer
from app.models.invoices import Invoice
from app.models.payments import Payment, PaymentAllocation
from app.models.reconciliation import ReconciliationException, ReconciliationMatch
from app.services.posting_service import PostingService


@pytest.mark.asyncio
async def test_hydrated_queue_and_bulk_approve_suggested(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
):
    tid = tenant_a["tenant"].id
    headers = tenant_a["headers"]
    today = date.today()

    cust = Customer(
        tenant_id=tid,
        name="Westlands Medical Clinic",
        phone="254711000111",
        credit_balance=Decimal("0.00"),
    )
    db_session.add(cust)
    await db_session.flush()

    inv1 = Invoice(
        tenant_id=tid,
        customer_id=cust.id,
        invoice_number="INV-P4-BULK-01",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("4000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("4000.00"),
        status="ISSUED_INTERNAL",
    )
    inv2 = Invoice(
        tenant_id=tid,
        customer_id=cust.id,
        invoice_number="INV-P4-BULK-02",
        issue_date=today,
        due_date=today + timedelta(days=14),
        total_amount=Decimal("2500.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("2500.00"),
        status="ISSUED_INTERNAL",
    )
    db_session.add_all([inv1, inv2])
    await db_session.flush()

    p1 = Payment(
        tenant_id=tid,
        customer_id=cust.id,
        provider="DARAJA",
        provider_reference="UAB9P4BULK1",
        sender_phone="254711000111",
        status="SUCCEEDED",
        amount=Decimal("4000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("4000.00"),
    )
    p2 = Payment(
        tenant_id=tid,
        customer_id=cust.id,
        provider="TUMA",
        provider_reference="UAB9P4BULK2",
        sender_phone="254711000111",
        status="SUCCEEDED",
        amount=Decimal("2500.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("2500.00"),
    )
    p_unmatched = Payment(
        tenant_id=tid,
        provider="DARAJA",
        provider_reference="UAB9P4NOINV",
        status="SUCCEEDED",
        amount=Decimal("900.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("900.00"),
    )
    db_session.add_all([p1, p2, p_unmatched])
    await db_session.flush()

    ex1 = ReconciliationException(
        tenant_id=tid,
        payment_id=p1.id,
        reason="SUGGESTED_MATCH",
        outcome="SUGGESTED",
        suggested_invoice_id=inv1.id,
        suggested_rule="R5_FUZZY_MATCH",
        confidence_score=Decimal("0.7800"),
        match_reasons={"reasons": ["Normalized phone matched", "Exact amount match"]},
        details="Suggested match to INV-P4-BULK-01",
        status="OPEN",
    )
    ex2 = ReconciliationException(
        tenant_id=tid,
        payment_id=p2.id,
        reason="SUGGESTED_MATCH",
        outcome="SUGGESTED",
        suggested_invoice_id=inv2.id,
        suggested_rule="R5_FUZZY_MATCH",
        confidence_score=Decimal("0.8100"),
        match_reasons={"reasons": ["Normalized phone matched", "Customer name matched"]},
        details="Suggested match to INV-P4-BULK-02",
        status="OPEN",
    )
    ex_no_sugg = ReconciliationException(
        tenant_id=tid,
        payment_id=p_unmatched.id,
        reason="UNMATCHED_PAYMENT",
        outcome="UNMATCHED",
        details="No matching invoice found",
        status="OPEN",
    )
    db_session.add_all([ex1, ex2, ex_no_sugg])
    await db_session.commit()

    # Verify hydrated fields in GET /exceptions
    list_res = await client.get("/api/v1/reconciliation/exceptions?status_filter=SUGGESTED", headers=headers)
    assert list_res.status_code == 200
    items = list_res.json()
    assert len(items) == 2
    by_id = {x["id"]: x for x in items}
    assert Decimal(str(by_id[ex1.id]["payment_amount"])) == Decimal("4000.00")
    assert by_id[ex1.id]["payment_reference"] == "UAB9P4BULK1"
    assert by_id[ex1.id]["suggested_invoice_number"] == "INV-P4-BULK-01"
    assert by_id[ex1.id]["suggested_customer_name"] == "Westlands Medical Clinic"
    assert Decimal(str(by_id[ex1.id]["suggested_invoice_balance_due"])) == Decimal("4000.00")

    # Bulk approve both suggested + 1 non-suggested (should approve 2, skip 1 safely)
    bulk_res = await client.post(
        "/api/v1/reconciliation/exceptions/bulk-approve",
        headers=headers,
        json={
            "exception_ids": [ex1.id, ex2.id, ex_no_sugg.id],
            "notes": "Morning supervisor batch approval",
        },
    )
    assert bulk_res.status_code == 200, bulk_res.text
    bulk_data = bulk_res.json()
    assert bulk_data["approved_count"] == 2
    assert bulk_data["failed_count"] == 1
    assert set(bulk_data["approved_ids"]) == {ex1.id, ex2.id}
    assert bulk_data["skipped"][0]["id"] == ex_no_sugg.id

    await db_session.refresh(inv1)
    await db_session.refresh(inv2)
    assert inv1.status == "PAID"
    assert inv2.status == "PAID"

    tb = await PostingService.generate_trial_balance(db_session, tid)
    assert tb.is_balanced is True
    assert tb.total_debits == Decimal("6500.00")

    # Audit trail endpoint reflects both item resolution and bulk approval with notes & actor email
    audit_res = await client.get("/api/v1/reconciliation/audit-trail", headers=headers)
    assert audit_res.status_code == 200
    actions = [a["action"] for a in audit_res.json()]
    assert "RECONCILIATION_BULK_APPROVED" in actions
    assert "RECONCILIATION_EXCEPTION_RESOLVED" in actions


@pytest.mark.asyncio
async def test_split_payment_allocation_ledger_audit_and_validation(
    db_session: AsyncSession,
    client: AsyncClient,
    tenant_a: dict,
    tenant_b: dict,
):
    tid_a = tenant_a["tenant"].id
    headers_a = tenant_a["headers"]
    headers_b = tenant_b["headers"]
    today = date.today()

    cust = Customer(
        tenant_id=tid_a,
        name="Nakuru Distributors",
        phone="254722888999",
        credit_balance=Decimal("0.00"),
    )
    db_session.add(cust)
    await db_session.flush()

    inv_a = Invoice(
        tenant_id=tid_a,
        customer_id=cust.id,
        invoice_number="INV-SPLIT-A",
        issue_date=today,
        due_date=today + timedelta(days=10),
        total_amount=Decimal("4500.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("4500.00"),
        status="ISSUED_INTERNAL",
    )
    inv_b = Invoice(
        tenant_id=tid_a,
        customer_id=cust.id,
        invoice_number="INV-SPLIT-B",
        issue_date=today,
        due_date=today + timedelta(days=10),
        total_amount=Decimal("5000.00"),
        paid_amount=Decimal("0.00"),
        balance_due=Decimal("5000.00"),
        status="ISSUED_INTERNAL",
    )
    db_session.add_all([inv_a, inv_b])
    await db_session.flush()

    pay = Payment(
        tenant_id=tid_a,
        customer_id=cust.id,
        provider="BANK",
        provider_reference="RTGS-SPLIT-10K",
        status="SUCCEEDED",
        amount=Decimal("10000.00"),
        allocated_amount=Decimal("0.00"),
        unallocated_amount=Decimal("10000.00"),
    )
    db_session.add(pay)
    await db_session.flush()

    ex = ReconciliationException(
        tenant_id=tid_a,
        payment_id=pay.id,
        reason="UNMATCHED_PAYMENT",
        outcome="UNMATCHED",
        details="Customer remitted lump-sum KSh 10,000 for multiple invoices.",
        status="OPEN",
    )
    db_session.add(ex)
    await db_session.commit()

    # 1. Invalid split exceeding unallocated -> 400 and no mutation
    bad_over = await client.post(
        f"/api/v1/reconciliation/exceptions/{ex.id}/split-allocate",
        headers=headers_a,
        json={
            "allocations": [
                {"invoice_id": inv_a.id, "amount": "4500.00"},
                {"invoice_id": inv_b.id, "amount": "6000.00"},  # exceeds inv_b & total
            ],
            "record_remaining_as_credit": False,
            "notes": "Should fail validation",
        },
    )
    assert bad_over.status_code == 400

    # 2. Cross-tenant isolation: Tenant B cannot split-allocate Tenant A's exception
    iso_res = await client.post(
        f"/api/v1/reconciliation/exceptions/{ex.id}/split-allocate",
        headers=headers_b,
        json={
            "allocations": [{"invoice_id": inv_a.id, "amount": "4500.00"}],
            "record_remaining_as_credit": False,
            "notes": "Cross-tenant attack",
        },
    )
    assert iso_res.status_code == 400

    # 3. Valid split: 4,500 to inv_a (full), 3,500 to inv_b (partial), 2,000 remainder -> customer credit (2110)
    split_res = await client.post(
        f"/api/v1/reconciliation/exceptions/{ex.id}/split-allocate",
        headers=headers_a,
        json={
            "allocations": [
                {"invoice_id": inv_a.id, "amount": "4500.00"},
                {"invoice_id": inv_b.id, "amount": "3500.00"},
            ],
            "record_remaining_as_credit": True,
            "notes": "Split lump sum RTGS-SPLIT-10K per remittance email",
        },
    )
    assert split_res.status_code == 200, split_res.text
    split_data = split_res.json()
    assert split_data["allocations_created"] == 2
    assert Decimal(str(split_data["total_allocated"])) == Decimal("8000.00")
    assert Decimal(str(split_data["customer_credit_added"])) == Decimal("2000.00")
    assert split_data["journal_entry_id"] is not None
    assert split_data["exception"]["status"] == "RESOLVED"

    await db_session.refresh(inv_a)
    await db_session.refresh(inv_b)
    await db_session.refresh(pay)
    await db_session.refresh(cust)
    assert inv_a.status == "PAID"
    assert inv_a.balance_due == Decimal("0.00")
    assert inv_b.status == "PARTIALLY_PAID"
    assert inv_b.paid_amount == Decimal("3500.00")
    assert inv_b.balance_due == Decimal("1500.00")
    assert pay.allocated_amount == Decimal("8000.00")
    assert pay.unallocated_amount == Decimal("2000.00")
    assert cust.credit_balance == Decimal("2000.00")

    # Verify balanced ledger lines on the split journal (DR 1020 10,000 == CR 1200 8,000 + CR 2110 2,000)
    j_id = split_data["journal_entry_id"]
    lines = list(
        (await db_session.execute(select(LedgerEntry).where(LedgerEntry.journal_entry_id == j_id))).scalars().all()
    )
    assert sum(l.amount for l in lines if l.entry_type == "DEBIT") == Decimal("10000.00")
    assert sum(l.amount for l in lines if l.entry_type == "CREDIT") == Decimal("10000.00")

    # Verify matches API hydrates invoice_number & payment_reference
    matches_res = await client.get("/api/v1/reconciliation/matches", headers=headers_a)
    assert matches_res.status_code == 200
    assert len(matches_res.json()) == 2
    assert all(m["payment_reference"] == "RTGS-SPLIT-10K" for m in matches_res.json())

    # Verify audit trail includes split entry with actor email & notes
    audit_res = await client.get("/api/v1/reconciliation/audit-trail", headers=headers_a)
    assert audit_res.status_code == 200
    split_audits = [a for a in audit_res.json() if a["action"] == "RECONCILIATION_SPLIT_ALLOCATED"]
    assert len(split_audits) == 1
    assert "RTGS-SPLIT-10K" in split_audits[0]["details"]["notes"]
    assert split_audits[0]["actor_email"] is not None
