from typing import List, Optional
from fastapi import APIRouter, Depends, File, Form, HTTPException, Query, UploadFile, status
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select

from app.core.database import get_db
from app.core.dependencies import TenantContext, require_permission
from app.models.banking import BankAccount, BankTransaction
from app.schemas.banking import (
    BankAccountCreate,
    BankAccountResponse,
    BankTransactionResponse,
    BankImportSummary,
)
from app.services.bank_import_service import BankImportService
from app.automation.queue_service import JobQueueService

router = APIRouter(prefix="/banking", tags=["Banking & Statement Imports"])


@router.get("/accounts", response_model=List[BankAccountResponse])
async def list_bank_accounts(
    context: TenantContext = Depends(require_permission("bank:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists bank accounts for the tenant."""
    stmt = (
        select(BankAccount)
        .where(BankAccount.tenant_id == context.tenant_id)
        .order_by(BankAccount.created_at.desc())
    )
    res = await db.execute(stmt)
    return res.scalars().all()


@router.post("/accounts", response_model=BankAccountResponse, status_code=status.HTTP_201_CREATED)
async def create_bank_account(
    account_data: BankAccountCreate,
    context: TenantContext = Depends(require_permission("bank:manage")),
    db: AsyncSession = Depends(get_db),
):
    """Registers a new business bank account."""
    account = BankAccount(
        tenant_id=context.tenant_id,
        bank_name=account_data.bank_name,
        account_number=account_data.account_number,
        account_name=account_data.account_name,
        branch=account_data.branch,
        currency=account_data.currency,
        current_balance=0,
        is_active=True,
    )
    db.add(account)
    await db.commit()
    await db.refresh(account)
    return account


@router.post("/accounts/{account_id}/import", response_model=BankImportSummary)
async def import_bank_statement(
    account_id: str,
    file: Optional[UploadFile] = File(None),
    csv_text: Optional[str] = Form(None),
    bank_format: str = Form("auto"),
    format_query: Optional[str] = Query(None, alias="format"),
    context: TenantContext = Depends(require_permission("bank:import")),
    db: AsyncSession = Depends(get_db),
):
    """
    Ingests bank statement CSV with SHA-256 row hash deduplication.
    Supports per-bank formats (auto, generic, equity, kcb, ncba, coop, mpesa_statement),
    safely rejects malformed rows, updates running account balance, and enqueues
    reconciliation when new statement rows are imported.
    """
    content = ""
    if file:
        file_bytes = await file.read()
        content = file_bytes.decode("utf-8", errors="replace")
    elif csv_text is not None:
        content = csv_text
    else:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Either a CSV file or csv_text form field must be provided",
        )

    chosen_format = format_query or bank_format
    try:
        summary = await BankImportService.import_csv_statement(
            db=db,
            tenant_id=context.tenant_id,
            bank_account_id=account_id,
            csv_text=content,
            bank_format=chosen_format,
        )
    except ValueError as e:
        msg = str(e)
        status_code = (
            status.HTTP_404_NOT_FOUND
            if "not found" in msg.lower()
            else status.HTTP_400_BAD_REQUEST
        )
        raise HTTPException(status_code=status_code, detail=msg)

    if summary.rows_imported > 0:
        await JobQueueService.enqueue_job(
            db=db,
            job_type="reconciliation.run",
            payload={"date_window_days": 7, "run_type": "BANK_CSV_IMPORT"},
            tenant_id=context.tenant_id,
            idempotency_key=(
                f"recon:bank_import:{context.tenant_id}:{account_id}:"
                f"{summary.rows_imported}:{summary.new_account_balance}"
            ),
            priority=40,
            created_by=context.user_id,
            commit=True,
        )

    return summary


@router.get("/accounts/{account_id}/transactions", response_model=List[BankTransactionResponse])
async def list_bank_transactions(
    account_id: str,
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
    context: TenantContext = Depends(require_permission("bank:view")),
    db: AsyncSession = Depends(get_db),
):
    """Lists ingested bank transactions for an account."""
    stmt = (
        select(BankTransaction)
        .where(
            BankTransaction.tenant_id == context.tenant_id,
            BankTransaction.bank_account_id == account_id,
        )
        .order_by(BankTransaction.transaction_date.desc())
        .offset(offset)
        .limit(limit)
    )
    res = await db.execute(stmt)
    return res.scalars().all()
