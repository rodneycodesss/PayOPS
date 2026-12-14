from datetime import datetime
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.core.dependencies import (
    TenantContext,
    require_any_permission,
)
from app.services.billing_service import BillingService


router = APIRouter(prefix="/billing", tags=["Billing, Usage Metering & Dunning"])


class SubscribePlanRequest(BaseModel):
    plan_code: str = Field(..., min_length=2, max_length=40)
    billing_phone: Optional[str] = Field(default=None, max_length=30)
    payment_channel: str = Field(default="MPESA_STK", max_length=30)


class ConfirmBillingPaymentRequest(BaseModel):
    succeeded: bool = True
    payment_reference: Optional[str] = Field(default=None, max_length=100)
    failure_reason: Optional[str] = Field(default=None, max_length=255)
    attempt_id: Optional[str] = Field(default=None, max_length=64)


class RunDunningRequest(BaseModel):
    as_of_iso: Optional[str] = Field(default=None, max_length=40)


@router.get("/overview")
async def get_billing_overview(
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "payment:view", "automation:view")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Returns plans catalog, subscription status, volume/SMS metering, prompts, and invoices."""
    return await BillingService.get_billing_overview(db=db, tenant_id=context.tenant_id)


@router.post("/subscribe", status_code=status.HTTP_201_CREATED)
async def subscribe_to_plan(
    data: SubscribePlanRequest,
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "payment:manage", "automation:manage")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Creates a billing invoice and initiates an M-Pesa subscription checkout for a paid plan."""
    try:
        return await BillingService.initiate_plan_subscription(
            db=db,
            tenant_id=context.tenant_id,
            target_plan_code=data.plan_code,
            billing_phone=data.billing_phone,
            payment_channel=data.payment_channel,
            actor_user_id=context.user_id,
            actor_email=context.user.email if context.user else None,
            commit=True,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/invoices/{billing_invoice_id}/confirm-payment")
async def confirm_billing_invoice_payment(
    billing_invoice_id: str,
    data: ConfirmBillingPaymentRequest,
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "payment:record", "payment:manage")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Records subscription invoice payment success or failure and updates plan/dunning state."""
    try:
        return await BillingService.record_subscription_payment_result(
            db=db,
            tenant_id=context.tenant_id,
            billing_invoice_id=billing_invoice_id,
            succeeded=data.succeeded,
            payment_reference=data.payment_reference,
            failure_reason=data.failure_reason,
            attempt_id=data.attempt_id,
            actor_user_id=context.user_id,
            actor_email=context.user.email if context.user else None,
            commit=True,
        )
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))


@router.post("/metering/evaluate")
async def evaluate_billing_metering(
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "automation:run", "automation:manage")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Evaluates monthly volume & SMS thresholds and creates upgrade prompts/renewals if due."""
    renewals = await BillingService.generate_due_monthly_invoices(
        db=db, tenant_id=context.tenant_id, commit=True
    )
    metering = await BillingService.evaluate_usage_metering(
        db=db, tenant_id=context.tenant_id, commit=True
    )
    return {**renewals, **metering}


@router.post("/dunning/run")
async def trigger_dunning_check(
    data: Optional[RunDunningRequest] = None,
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "automation:run", "automation:manage")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Advances any due overdue subscription invoices for this tenant through dunning stages."""
    as_of = None
    if data and data.as_of_iso:
        try:
            as_of = datetime.fromisoformat(data.as_of_iso)
        except ValueError:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid ISO datetime format for as_of_iso.",
            )
    return await BillingService.process_dunning(
        db=db,
        tenant_id=context.tenant_id,
        as_of=as_of,
        commit=True,
    )


@router.post("/prompts/{prompt_id}/dismiss")
async def dismiss_upgrade_prompt(
    prompt_id: str,
    context: TenantContext = Depends(
        require_any_permission("tenant:manage", "payment:view", "automation:manage")
    ),
    db: AsyncSession = Depends(get_db),
):
    """Marks an active upgrade prompt dismissed for the current billing cycle."""
    try:
        prompt = await BillingService.dismiss_upgrade_prompt(
            db=db,
            tenant_id=context.tenant_id,
            prompt_id=prompt_id,
            actor_user_id=context.user_id,
            actor_email=context.user.email if context.user else None,
        )
        return {"id": prompt.id, "status": prompt.status}
    except LookupError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc))
