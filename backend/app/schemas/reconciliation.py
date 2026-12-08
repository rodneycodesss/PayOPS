from datetime import datetime
from decimal import Decimal
from typing import Any, Dict, List, Optional
from pydantic import BaseModel, ConfigDict, Field


class ReconciliationRunCreate(BaseModel):
    date_window_days: int = Field(3, ge=1, le=30, description="Window in days for Tier 4 date matching")
    dry_run: bool = Field(False, description="Simulate matching without committing allocations")


class ReconciliationMatchResponse(BaseModel):
    id: str
    tenant_id: str
    run_id: Optional[str]
    payment_id: Optional[str]
    invoice_id: Optional[str]
    bank_transaction_id: Optional[str]
    rule_applied: str
    confidence: str
    confidence_score: Decimal = Decimal("1.0000")
    outcome: str = "MATCHED"
    journal_entry_id: Optional[str] = None
    match_reasons: Optional[Dict[str, Any]] = None
    is_late_payment: bool = False
    time_to_match_seconds: Optional[int] = None
    matched_amount: Decimal
    currency: str
    invoice_number: Optional[str] = None
    payment_reference: Optional[str] = None
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ReconciliationExceptionResponse(BaseModel):
    id: str
    tenant_id: str
    run_id: Optional[str]
    payment_id: Optional[str]
    bank_transaction_id: Optional[str]
    reason: str
    outcome: str = "UNMATCHED"
    suggested_invoice_id: Optional[str] = None
    suggested_rule: Optional[str] = None
    confidence_score: Optional[Decimal] = None
    match_reasons: Optional[Dict[str, Any]] = None
    details: Optional[str]
    status: str
    resolution_notes: Optional[str]
    resolved_by: Optional[str]
    resolved_at: Optional[datetime]
    created_at: datetime
    # Hydrated context fields for exception workflow UI
    payment_amount: Optional[Decimal] = None
    payment_unallocated_amount: Optional[Decimal] = None
    payment_reference: Optional[str] = None
    payment_provider: Optional[str] = None
    payment_sender_phone: Optional[str] = None
    payment_sender_name: Optional[str] = None
    payment_account_reference: Optional[str] = None
    payment_date: Optional[datetime] = None
    suggested_invoice_number: Optional[str] = None
    suggested_customer_name: Optional[str] = None
    suggested_invoice_balance_due: Optional[Decimal] = None
    bank_tx_reference: Optional[str] = None
    bank_tx_amount: Optional[Decimal] = None
    bank_tx_description: Optional[str] = None

    model_config = ConfigDict(from_attributes=True)


class ReconciliationMetricsResponse(BaseModel):
    tenant_id: str
    total_settled_payments: int
    matched_payments_count: int
    auto_matched_count: int
    manual_matched_count: int
    suggested_count: int
    open_exceptions_count: int
    auto_match_rate_pct: float
    avg_time_to_match_seconds: Optional[float]
    unreconciled_bank_transactions: int
    ledger_balanced: bool


class ReconciliationRunResponse(BaseModel):
    id: str
    tenant_id: str
    run_type: str
    status: str
    total_candidates: int
    matched_count: int
    exception_count: int
    summary_notes: Optional[str]
    started_at: datetime
    completed_at: Optional[datetime]
    created_at: datetime

    model_config = ConfigDict(from_attributes=True)


class ExceptionResolveRequest(BaseModel):
    action: str = Field(..., description="ALLOCATE_INVOICE, RECORD_CUSTOMER_CREDIT, or DISMISS")
    invoice_id: Optional[str] = Field(None, description="Target invoice ID if action is ALLOCATE_INVOICE")
    resolution_notes: str = Field(..., min_length=3, max_length=500)


class BulkApproveRequest(BaseModel):
    exception_ids: List[str] = Field(..., min_length=1, max_length=100)
    notes: Optional[str] = Field(None, max_length=500)


class BulkApproveResponse(BaseModel):
    approved_count: int
    failed_count: int
    approved_ids: List[str]
    skipped: List[Dict[str, str]] = []


class SplitAllocationItem(BaseModel):
    invoice_id: str
    amount: Decimal = Field(..., gt=Decimal("0.00"))


class SplitAllocateRequest(BaseModel):
    allocations: List[SplitAllocationItem] = Field(..., min_length=1, max_length=50)
    record_remaining_as_credit: bool = Field(False)
    notes: str = Field(..., min_length=3, max_length=500)


class SplitAllocateResponse(BaseModel):
    exception: ReconciliationExceptionResponse
    allocations_created: int
    total_allocated: Decimal
    customer_credit_added: Decimal
    journal_entry_id: Optional[str] = None
