"""Add native automation engine tables: scheduled_tasks, jobs, job_runs, automation_rules

Revision ID: 0005_add_native_automation_engine
Revises: 0004_add_auth_otps
Create Date: 2026-12-07 23:35:00.000000

"""
from typing import Sequence, Union
from alembic import op
import sqlalchemy as sa

revision: str = '0005_add_native_automation_engine'
down_revision: Union[str, None] = '0004_add_auth_otps'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        'scheduled_tasks',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('tenant_id', sa.String(36), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=True),
        sa.Column('scope_key', sa.String(64), nullable=False, server_default='__global__'),
        sa.Column('task_key', sa.String(100), nullable=False),
        sa.Column('name', sa.String(150), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('job_type', sa.String(100), nullable=False),
        sa.Column('cron_expression', sa.String(100), nullable=False),
        sa.Column('timezone', sa.String(50), nullable=False, server_default='Africa/Nairobi'),
        sa.Column('payload', sa.JSON(), nullable=True),
        sa.Column('is_active', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('last_run_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('next_run_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('last_job_id', sa.String(36), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('scope_key', 'task_key', name='uq_scheduled_tasks_scope_key'),
    )
    op.create_index('ix_scheduled_tasks_tenant_id', 'scheduled_tasks', ['tenant_id'])
    op.create_index('ix_scheduled_tasks_job_type', 'scheduled_tasks', ['job_type'])
    op.create_index('ix_scheduled_tasks_is_active', 'scheduled_tasks', ['is_active'])
    op.create_index('ix_scheduled_tasks_next_run_at', 'scheduled_tasks', ['next_run_at'])
    op.create_index('ix_scheduled_tasks_active_next', 'scheduled_tasks', ['is_active', 'next_run_at'])

    op.create_table(
        'jobs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('tenant_id', sa.String(36), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=True),
        sa.Column('job_type', sa.String(100), nullable=False),
        sa.Column('payload', sa.JSON(), nullable=True),
        sa.Column('status', sa.String(30), nullable=False, server_default='QUEUED'),
        sa.Column('priority', sa.Integer(), nullable=False, server_default='100'),
        sa.Column('idempotency_scope', sa.String(64), nullable=False, server_default='__global__'),
        sa.Column('idempotency_key', sa.String(150), nullable=True),
        sa.Column('attempts', sa.Integer(), nullable=False, server_default='0'),
        sa.Column('max_attempts', sa.Integer(), nullable=False, server_default='5'),
        sa.Column('backoff_seconds', sa.Integer(), nullable=False, server_default='30'),
        sa.Column('run_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('locked_until', sa.DateTime(timezone=True), nullable=True),
        sa.Column('locked_by', sa.String(120), nullable=True),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('completed_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('last_error', sa.Text(), nullable=True),
        sa.Column('last_result', sa.JSON(), nullable=True),
        sa.Column('scheduled_task_id', sa.String(36), sa.ForeignKey('scheduled_tasks.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_by', sa.String(36), sa.ForeignKey('users.id', ondelete='SET NULL'), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('idempotency_scope', 'idempotency_key', name='uq_jobs_scope_idempotency'),
    )
    op.create_index('ix_jobs_tenant_id', 'jobs', ['tenant_id'])
    op.create_index('ix_jobs_job_type', 'jobs', ['job_type'])
    op.create_index('ix_jobs_status', 'jobs', ['status'])
    op.create_index('ix_jobs_run_at', 'jobs', ['run_at'])
    op.create_index('ix_jobs_locked_until', 'jobs', ['locked_until'])
    op.create_index('ix_jobs_scheduled_task_id', 'jobs', ['scheduled_task_id'])
    op.create_index('ix_jobs_claim_queue', 'jobs', ['status', 'run_at', 'locked_until', 'priority'])
    op.create_index('ix_jobs_tenant_status', 'jobs', ['tenant_id', 'status'])

    op.create_table(
        'job_runs',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('job_id', sa.String(36), sa.ForeignKey('jobs.id', ondelete='CASCADE'), nullable=False),
        sa.Column('tenant_id', sa.String(36), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=True),
        sa.Column('attempt_number', sa.Integer(), nullable=False),
        sa.Column('worker_id', sa.String(120), nullable=False),
        sa.Column('trigger_source', sa.String(50), nullable=False),
        sa.Column('status', sa.String(30), nullable=False),
        sa.Column('started_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('finished_at', sa.DateTime(timezone=True), nullable=True),
        sa.Column('duration_ms', sa.Integer(), nullable=True),
        sa.Column('result_summary', sa.JSON(), nullable=True),
        sa.Column('error_message', sa.Text(), nullable=True),
        sa.Column('error_traceback', sa.Text(), nullable=True),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index('ix_job_runs_job_id', 'job_runs', ['job_id'])
    op.create_index('ix_job_runs_tenant_id', 'job_runs', ['tenant_id'])
    op.create_index('ix_job_runs_job_attempt', 'job_runs', ['job_id', 'attempt_number'])

    op.create_table(
        'automation_rules',
        sa.Column('id', sa.String(36), primary_key=True),
        sa.Column('tenant_id', sa.String(36), sa.ForeignKey('tenants.id', ondelete='CASCADE'), nullable=False),
        sa.Column('rule_key', sa.String(100), nullable=False),
        sa.Column('name', sa.String(150), nullable=False),
        sa.Column('description', sa.Text(), nullable=True),
        sa.Column('job_type', sa.String(100), nullable=False),
        sa.Column('is_enabled', sa.Boolean(), nullable=False, server_default=sa.text('true')),
        sa.Column('config_json', sa.JSON(), nullable=False),
        sa.Column('created_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column('updated_at', sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint('tenant_id', 'rule_key', name='uq_automation_rules_tenant_key'),
    )
    op.create_index('ix_automation_rules_tenant_id', 'automation_rules', ['tenant_id'])


def downgrade() -> None:
    op.drop_index('ix_automation_rules_tenant_id', table_name='automation_rules')
    op.drop_table('automation_rules')

    op.drop_index('ix_job_runs_job_attempt', table_name='job_runs')
    op.drop_index('ix_job_runs_tenant_id', table_name='job_runs')
    op.drop_index('ix_job_runs_job_id', table_name='job_runs')
    op.drop_table('job_runs')

    op.drop_index('ix_jobs_tenant_status', table_name='jobs')
    op.drop_index('ix_jobs_claim_queue', table_name='jobs')
    op.drop_index('ix_jobs_scheduled_task_id', table_name='jobs')
    op.drop_index('ix_jobs_locked_until', table_name='jobs')
    op.drop_index('ix_jobs_run_at', table_name='jobs')
    op.drop_index('ix_jobs_status', table_name='jobs')
    op.drop_index('ix_jobs_job_type', table_name='jobs')
    op.drop_index('ix_jobs_tenant_id', table_name='jobs')
    op.drop_table('jobs')

    op.drop_index('ix_scheduled_tasks_active_next', table_name='scheduled_tasks')
    op.drop_index('ix_scheduled_tasks_next_run_at', table_name='scheduled_tasks')
    op.drop_index('ix_scheduled_tasks_is_active', table_name='scheduled_tasks')
    op.drop_index('ix_scheduled_tasks_job_type', table_name='scheduled_tasks')
    op.drop_index('ix_scheduled_tasks_tenant_id', table_name='scheduled_tasks')
    op.drop_table('scheduled_tasks')
