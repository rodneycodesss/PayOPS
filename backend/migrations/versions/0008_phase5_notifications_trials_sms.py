"""Add tenant subscriptions, monthly SMS usage quotas, and idempotent notification metadata

Revision ID: 0008_phase5_notifications_trials_sms
Revises: 0007_phase3_recon_ledger_locking
Create Date: 2026-12-08 03:06:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = "0008_phase5_notifications_trials_sms"
down_revision: Union[str, None] = "0007_phase3_recon_ledger_locking"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "tenant_subscriptions",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("plan_code", sa.String(40), nullable=False, server_default="FREE_TRIAL"),
        sa.Column("status", sa.String(40), nullable=False, server_default="TRIALING"),
        sa.Column("trial_started_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("trial_ends_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column(
            "trial_collection_cap_kes",
            sa.Numeric(18, 2),
            nullable=False,
            server_default="80000.00",
        ),
        sa.Column("trial_warning_80pct_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trial_warning_expiry_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("trial_restricted_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("restriction_reason", sa.String(120), nullable=True),
        sa.Column("current_period_start", sa.DateTime(timezone=True), nullable=True),
        sa.Column("current_period_end", sa.DateTime(timezone=True), nullable=True),
        sa.Column("sms_quota_override", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index("ix_tenant_subscriptions_tenant_id", "tenant_subscriptions", ["tenant_id"])
    op.create_index("ix_tenant_subscriptions_plan_code", "tenant_subscriptions", ["plan_code"])
    op.create_index("ix_tenant_subscriptions_status", "tenant_subscriptions", ["status"])

    op.create_table(
        "sms_usage_monthly",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column(
            "tenant_id",
            sa.String(36),
            sa.ForeignKey("tenants.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("period_ym", sa.String(7), nullable=False),
        sa.Column("sms_sent_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("quota_limit", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("last_sent_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("tenant_id", "period_ym", name="uq_sms_usage_tenant_period"),
    )
    op.create_index("ix_sms_usage_monthly_tenant_id", "sms_usage_monthly", ["tenant_id"])
    op.create_index("ix_sms_usage_tenant_period", "sms_usage_monthly", ["tenant_id", "period_ym"])

    with op.batch_alter_table("notifications") as batch_op:
        batch_op.add_column(sa.Column("event_type", sa.String(60), nullable=True))
        batch_op.add_column(sa.Column("resource_type", sa.String(50), nullable=True))
        batch_op.add_column(sa.Column("resource_id", sa.String(64), nullable=True))
        batch_op.add_column(sa.Column("idempotency_key", sa.String(160), nullable=True))
        batch_op.add_column(sa.Column("provider_message_id", sa.String(120), nullable=True))
        batch_op.add_column(sa.Column("metadata_json", sa.JSON(), nullable=True))
        batch_op.create_unique_constraint(
            "uq_notifications_tenant_idem", ["tenant_id", "idempotency_key"]
        )
        batch_op.create_index("ix_notifications_event_type", ["event_type"])
        batch_op.create_index("ix_notifications_tenant_status", ["tenant_id", "status"])


def downgrade() -> None:
    with op.batch_alter_table("notifications") as batch_op:
        batch_op.drop_index("ix_notifications_tenant_status")
        batch_op.drop_index("ix_notifications_event_type")
        batch_op.drop_constraint("uq_notifications_tenant_idem", type_="unique")
        batch_op.drop_column("metadata_json")
        batch_op.drop_column("provider_message_id")
        batch_op.drop_column("idempotency_key")
        batch_op.drop_column("resource_id")
        batch_op.drop_column("resource_type")
        batch_op.drop_column("event_type")

    op.drop_index("ix_sms_usage_tenant_period", table_name="sms_usage_monthly")
    op.drop_index("ix_sms_usage_monthly_tenant_id", table_name="sms_usage_monthly")
    op.drop_table("sms_usage_monthly")

    op.drop_index("ix_tenant_subscriptions_status", table_name="tenant_subscriptions")
    op.drop_index("ix_tenant_subscriptions_plan_code", table_name="tenant_subscriptions")
    op.drop_index("ix_tenant_subscriptions_tenant_id", table_name="tenant_subscriptions")
    op.drop_table("tenant_subscriptions")
