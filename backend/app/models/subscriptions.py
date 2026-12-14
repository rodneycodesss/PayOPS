import uuid
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Dict, Optional
from sqlalchemy import DateTime, ForeignKey, Integer, JSON, Numeric, String, Text, UniqueConstraint, Index
from sqlalchemy.orm import Mapped, mapped_column

from app.core.database import Base, TimestampMixin, TenantMixin


class TenantSubscription(Base, TimestampMixin, TenantMixin):
    """
    Authoritative per-tenant subscription plan, 14-day / KSh 80K free trial state,
    warning timestamps, and auto-restriction tracking.
    """

    __tablename__ = "tenant_subscriptions"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        unique=True,
        index=True,
    )

    # FREE_TRIAL | STARTER | BUSINESS | GROWTH | SCALE
    plan_code: Mapped[str] = mapped_column(String(40), default="FREE_TRIAL", nullable=False, index=True)
    # TRIALING | ACTIVE | PAST_DUE | RESTRICTED | CANCELLED
    status: Mapped[str] = mapped_column(String(40), default="TRIALING", nullable=False, index=True)

    trial_started_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    trial_ends_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc) + timedelta(days=14),
        nullable=False,
    )
    trial_collection_cap_kes: Mapped[Decimal] = mapped_column(
        Numeric(18, 2), default=Decimal("80000.00"), nullable=False
    )

    trial_warning_80pct_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_warning_expiry_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    trial_restricted_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    restriction_reason: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)

    current_period_start: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    current_period_end: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    sms_quota_override: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class SmsUsageMonthly(Base, TimestampMixin, TenantMixin):
    """Tracks per-tenant monthly outbound SMS count against plan quotas."""

    __tablename__ = "sms_usage_monthly"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)  # YYYY-MM
    sms_sent_count: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    quota_limit: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    last_sent_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "period_ym", name="uq_sms_usage_tenant_period"),
        Index("ix_sms_usage_tenant_period", "tenant_id", "period_ym"),
    )


class BillingInvoice(Base, TimestampMixin, TenantMixin):
    """SaaS subscription billing invoice with dunning progression state."""

    __tablename__ = "billing_invoices"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subscription_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenant_subscriptions.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    invoice_number: Mapped[str] = mapped_column(String(50), unique=True, nullable=False, index=True)
    plan_code: Mapped[str] = mapped_column(String(40), nullable=False)
    billing_period_ym: Mapped[str] = mapped_column(String(7), nullable=False)
    amount_kes: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    currency: Mapped[str] = mapped_column(String(3), default="KES", nullable=False)

    # PENDING | PAID | PAST_DUE | FAILED | CANCELLED
    status: Mapped[str] = mapped_column(String(30), default="PENDING", nullable=False, index=True)
    due_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    paid_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    payment_reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    checkout_request_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)

    dunning_stage: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    dunning_attempts: Mapped[int] = mapped_column(Integer, default=0, nullable=False)
    next_dunning_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)
    last_dunning_error: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    last_notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "billing_period_ym", "plan_code", name="uq_billing_inv_tenant_period_plan"),
        Index("ix_billing_inv_tenant_status", "tenant_id", "status"),
        Index("ix_billing_inv_dunning", "status", "next_dunning_at"),
    )


class SubscriptionPaymentAttempt(Base, TimestampMixin, TenantMixin):
    """Audit trail of subscription payment attempts (STK push or reference verification)."""

    __tablename__ = "subscription_payment_attempts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    billing_invoice_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("billing_invoices.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    payment_channel: Mapped[str] = mapped_column(String(30), default="MPESA_STK", nullable=False)
    amount_kes: Mapped[Decimal] = mapped_column(Numeric(18, 2), nullable=False)
    phone_masked: Mapped[Optional[str]] = mapped_column(String(30), nullable=True)
    checkout_request_id: Mapped[Optional[str]] = mapped_column(String(100), nullable=True, index=True)
    provider_reference: Mapped[Optional[str]] = mapped_column(String(100), nullable=True)
    # INITIATED | SUCCEEDED | FAILED
    status: Mapped[str] = mapped_column(String(30), default="INITIATED", nullable=False, index=True)
    failure_reason: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    attempted_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc), nullable=False
    )
    completed_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)


class UpgradePrompt(Base, TimestampMixin, TenantMixin):
    """Metered usage / quota upgrade prompts triggered at 80% or 100% plan utilization."""

    __tablename__ = "upgrade_prompts"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    tenant_id: Mapped[str] = mapped_column(
        String(36),
        ForeignKey("tenants.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    current_plan_code: Mapped[str] = mapped_column(String(40), nullable=False)
    recommended_plan_code: Mapped[str] = mapped_column(String(40), nullable=False)
    # MONTHLY_VOLUME_80PCT | MONTHLY_VOLUME_EXCEEDED | SMS_QUOTA_EXCEEDED | TRIAL_LIMIT
    trigger_reason: Mapped[str] = mapped_column(String(60), nullable=False)
    period_ym: Mapped[str] = mapped_column(String(7), nullable=False)
    # OPEN | DISMISSED | CONVERTED
    status: Mapped[str] = mapped_column(String(30), default="OPEN", nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    metadata_json: Mapped[Optional[Dict[str, Any]]] = mapped_column(JSON, nullable=True)
    notified_at: Mapped[Optional[datetime]] = mapped_column(DateTime(timezone=True), nullable=True)

    __table_args__ = (
        UniqueConstraint("tenant_id", "period_ym", "trigger_reason", name="uq_upgrade_prompt_tenant_period_reason"),
        Index("ix_upgrade_prompt_tenant_status", "tenant_id", "status"),
    )
