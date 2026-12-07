"""Extend tuma_webhook_events with raw payload, headers, transaction ID, and authenticity metadata

Revision ID: 0006_phase2_webhook_and_ingest
Revises: 0005_add_native_automation_engine
Create Date: 2026-12-08 00:08:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = '0006_phase2_webhook_and_ingest'
down_revision: Union[str, None] = '0005_add_native_automation_engine'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.batch_alter_table('tuma_webhook_events') as batch_op:
        batch_op.add_column(sa.Column('webhook_event_id', sa.String(36), nullable=True))
        batch_op.add_column(sa.Column('transaction_id', sa.String(120), nullable=True))
        batch_op.add_column(sa.Column('checkout_request_id', sa.String(120), nullable=True))
        batch_op.add_column(sa.Column('mpesa_receipt', sa.String(120), nullable=True))
        batch_op.add_column(sa.Column('raw_body_text', sa.Text(), nullable=True))
        batch_op.add_column(sa.Column('headers_json', sa.JSON(), nullable=True))
        batch_op.add_column(
            sa.Column('authenticity_status', sa.String(40), nullable=False, server_default='TOKEN_VERIFIED')
        )
        batch_op.add_column(sa.Column('processing_error', sa.Text(), nullable=True))
        batch_op.create_foreign_key(
            'fk_tuma_webhook_events_webhook_event_id',
            'webhook_events',
            ['webhook_event_id'],
            ['id'],
            ondelete='SET NULL',
        )
        batch_op.create_index('ix_tuma_webhook_events_webhook_event_id', ['webhook_event_id'])
        batch_op.create_index('ix_tuma_webhook_events_transaction_id', ['transaction_id'])
        batch_op.create_index('ix_tuma_webhook_events_checkout_request_id', ['checkout_request_id'])
        batch_op.create_index('ix_tuma_webhook_events_mpesa_receipt', ['mpesa_receipt'])


def downgrade() -> None:
    with op.batch_alter_table('tuma_webhook_events') as batch_op:
        batch_op.drop_index('ix_tuma_webhook_events_mpesa_receipt')
        batch_op.drop_index('ix_tuma_webhook_events_checkout_request_id')
        batch_op.drop_index('ix_tuma_webhook_events_transaction_id')
        batch_op.drop_index('ix_tuma_webhook_events_webhook_event_id')
        batch_op.drop_constraint('fk_tuma_webhook_events_webhook_event_id', type_='foreignkey')
        batch_op.drop_column('processing_error')
        batch_op.drop_column('authenticity_status')
        batch_op.drop_column('headers_json')
        batch_op.drop_column('raw_body_text')
        batch_op.drop_column('mpesa_receipt')
        batch_op.drop_column('checkout_request_id')
        batch_op.drop_column('transaction_id')
        batch_op.drop_column('webhook_event_id')
