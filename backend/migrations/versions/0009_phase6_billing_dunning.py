"""Add Phase 6 subscription billing invoices, payment attempts, and upgrade prompts

Revision ID: 0009_phase6_billing_dunning
Revises: 0008_phase5_notifications_trials_sms
Create Date: 2026-12-14 17:00:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0009_phase6_billing_dunning"
down_revision: Union[str, None] = "0008_phase5_notifications_trials_sms"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "billing_invoices",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "subscription_id",
            sa.String(36),
            sa.ForeignKey("tenant_subscriptions.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("invoice_number", sa.String(50), nullable=False, unique=True),
        sa.Column("plan_code", sa.String(40), nullable=False),
        sa.Column("billing_period_ym", sa.String(7), nullable=False),
        sa.Column("amount_kes", sa.Numeric(18, 2), nullable=False),
        sa.Column("currency", sa.String(3), nullable=False, server_default="KES"),
        sa.Column("status", sa.String(30), nullable=False, server_default="PENDING"),
        sa.Column("due_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("paid_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("payment_reference", sa.String(100), nullable=True),
        sa.Column("checkout_request_id", sa.String(100), nullable=True),
        sa.Column("dunning_stage", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("dunning_attempts", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("next_dunning_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_dunning_error", sa.String(255), nullable=True),
        sa.Column("last_notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "billing_period_ym",
            "plan_code",
            name="uq_billing_inv_tenant_period_plan",
        ),
    )
    op.create_index("ix_billing_invoices_tenant_id", "billing_invoices", ["tenant_id"])
    op.create_index("ix_billing_invoices_subscription_id", "billing_invoices", ["subscription_id"])
    op.create_index("ix_billing_invoices_invoice_number", "billing_invoices", ["invoice_number"])
    op.create_index("ix_billing_invoices_status", "billing_invoices", ["status"])
    op.create_index("ix_billing_invoices_checkout_request_id", "billing_invoices", ["checkout_request_id"])
    op.create_index("ix_billing_inv_tenant_status", "billing_invoices", ["tenant_id", "status"])
    op.create_index("ix_billing_inv_dunning", "billing_invoices", ["status", "next_dunning_at"])

    op.create_table(
        "subscription_payment_attempts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column(
            "billing_invoice_id",
            sa.String(36),
            sa.ForeignKey("billing_invoices.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("payment_channel", sa.String(30), nullable=False, server_default="MPESA_STK"),
        sa.Column("amount_kes", sa.Numeric(18, 2), nullable=False),
        sa.Column("phone_masked", sa.String(30), nullable=True),
        sa.Column("checkout_request_id", sa.String(100), nullable=True),
        sa.Column("provider_reference", sa.String(100), nullable=True),
        sa.Column("status", sa.String(30), nullable=False, server_default="INITIATED"),
        sa.Column("failure_reason", sa.String(255), nullable=True),
        sa.Column("attempted_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("completed_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_subscription_payment_attempts_tenant_id", "subscription_payment_attempts", ["tenant_id"])
    op.create_index(
        "ix_subscription_payment_attempts_billing_invoice_id",
        "subscription_payment_attempts",
        ["billing_invoice_id"],
    )
    op.create_index(
        "ix_subscription_payment_attempts_checkout_request_id",
        "subscription_payment_attempts",
        ["checkout_request_id"],
    )
    op.create_index("ix_subscription_payment_attempts_status", "subscription_payment_attempts", ["status"])

    op.create_table(
        "upgrade_prompts",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("current_plan_code", sa.String(40), nullable=False),
        sa.Column("recommended_plan_code", sa.String(40), nullable=False),
        sa.Column("trigger_reason", sa.String(60), nullable=False),
        sa.Column("period_ym", sa.String(7), nullable=False),
        sa.Column("status", sa.String(30), nullable=False, server_default="OPEN"),
        sa.Column("message", sa.Text(), nullable=False),
        sa.Column("metadata_json", sa.JSON(), nullable=True),
        sa.Column("notified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint(
            "tenant_id",
            "period_ym",
            "trigger_reason",
            name="uq_upgrade_prompt_tenant_period_reason",
        ),
    )
    op.create_index("ix_upgrade_prompts_tenant_id", "upgrade_prompts", ["tenant_id"])
    op.create_index("ix_upgrade_prompts_status", "upgrade_prompts", ["status"])
    op.create_index("ix_upgrade_prompt_tenant_status", "upgrade_prompts", ["tenant_id", "status"])


def downgrade() -> None:
    op.drop_index("ix_upgrade_prompt_tenant_status", table_name="upgrade_prompts")
    op.drop_index("ix_upgrade_prompts_status", table_name="upgrade_prompts")
    op.drop_index("ix_upgrade_prompts_tenant_id", table_name="upgrade_prompts")
    op.drop_table("upgrade_prompts")

    op.drop_index("ix_subscription_payment_attempts_status", table_name="subscription_payment_attempts")
    op.drop_index("ix_subscription_payment_attempts_checkout_request_id", table_name="subscription_payment_attempts")
    op.drop_index("ix_subscription_payment_attempts_billing_invoice_id", table_name="subscription_payment_attempts")
    op.drop_index("ix_subscription_payment_attempts_tenant_id", table_name="subscription_payment_attempts")
    op.drop_table("subscription_payment_attempts")

    op.drop_index("ix_billing_inv_dunning", table_name="billing_invoices")
    op.drop_index("ix_billing_inv_tenant_status", table_name="billing_invoices")
    op.drop_index("ix_billing_invoices_checkout_request_id", table_name="billing_invoices")
    op.drop_index("ix_billing_invoices_status", table_name="billing_invoices")
    op.drop_index("ix_billing_invoices_invoice_number", table_name="billing_invoices")
    op.drop_index("ix_billing_invoices_subscription_id", table_name="billing_invoices")
    op.drop_index("ix_billing_invoices_tenant_id", table_name="billing_invoices")
    op.drop_table("billing_invoices")
