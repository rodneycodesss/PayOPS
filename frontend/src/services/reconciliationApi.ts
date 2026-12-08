import { apiRequest } from './api';

export interface ReconciliationMetrics {
  tenant_id: string;
  total_settled_payments: number;
  matched_payments_count: number;
  auto_matched_count: number;
  manual_matched_count: number;
  suggested_count: number;
  open_exceptions_count: number;
  auto_match_rate_pct: number;
  avg_time_to_match_seconds: number | null;
  unreconciled_bank_transactions: number;
  ledger_balanced: boolean;
}

export interface ReconciliationExceptionItem {
  id: string;
  tenant_id: string;
  run_id: string | null;
  payment_id: string | null;
  bank_transaction_id: string | null;
  reason: string;
  outcome: 'SUGGESTED' | 'UNMATCHED' | string;
  suggested_invoice_id: string | null;
  suggested_rule: string | null;
  confidence_score: string | number | null;
  match_reasons: {
    reasons?: string[];
    invoice_number?: string;
    invoice_balance_due?: string;
    [key: string]: any;
  } | null;
  details: string | null;
  status: 'OPEN' | 'RESOLVED' | 'DISMISSED' | string;
  resolution_notes: string | null;
  resolved_by: string | null;
  resolved_at: string | null;
  created_at: string;
  payment_amount: string | number | null;
  payment_unallocated_amount: string | number | null;
  payment_reference: string | null;
  payment_provider: string | null;
  payment_sender_phone: string | null;
  payment_sender_name: string | null;
  payment_account_reference: string | null;
  payment_date: string | null;
  suggested_invoice_number: string | null;
  suggested_customer_name: string | null;
  suggested_invoice_balance_due: string | number | null;
  bank_tx_reference: string | null;
  bank_tx_amount: string | number | null;
  bank_tx_description: string | null;
}

export interface ReconciliationMatchItem {
  id: string;
  tenant_id: string;
  run_id: string | null;
  payment_id: string | null;
  invoice_id: string | null;
  bank_transaction_id: string | null;
  rule_applied: string;
  confidence: string;
  confidence_score: string | number;
  outcome: string;
  journal_entry_id: string | null;
  match_reasons: Record<string, any> | null;
  is_late_payment: boolean;
  time_to_match_seconds: number | null;
  matched_amount: string | number;
  currency: string;
  invoice_number: string | null;
  payment_reference: string | null;
  created_at: string;
}

export interface OpenInvoiceOption {
  id: string;
  invoice_number: string;
  customer_id: string;
  customer_name?: string | null;
  status: string;
  total_amount: string | number;
  paid_amount: string | number;
  balance_due: string | number;
  due_date: string;
}

export interface ReconciliationAuditEntry {
  id: string;
  actor_id: string | null;
  actor_email: string | null;
  action: string;
  resource_type: string;
  resource_id: string | null;
  details: Record<string, any> | null;
  created_at: string;
}

export interface BulkApproveResult {
  approved_count: number;
  failed_count: number;
  approved_ids: string[];
  skipped: Array<{ id: string; reason: string }>;
}

export interface SplitAllocateResult {
  exception: ReconciliationExceptionItem;
  allocations_created: number;
  total_allocated: string | number;
  customer_credit_added: string | number;
  journal_entry_id: string | null;
}

export const reconciliationApi = {
  getMetrics: () => apiRequest<ReconciliationMetrics>('/reconciliation/metrics'),

  listExceptions: (statusFilter = 'OPEN') =>
    apiRequest<ReconciliationExceptionItem[]>(
      `/reconciliation/exceptions?status_filter=${encodeURIComponent(statusFilter)}&limit=100`
    ),

  listMatches: () =>
    apiRequest<ReconciliationMatchItem[]>('/reconciliation/matches?limit=100'),

  listAuditTrail: () =>
    apiRequest<ReconciliationAuditEntry[]>('/reconciliation/audit-trail?limit=100'),

  listInvoices: () => apiRequest<OpenInvoiceOption[]>('/invoices/?limit=200'),

  triggerRun: (dateWindowDays = 3) =>
    apiRequest<any>('/reconciliation/runs', {
      method: 'POST',
      body: JSON.stringify({ date_window_days: dateWindowDays }),
    }),

  triggerEodSettlement: () =>
    apiRequest<{
      run_id: string;
      target_date: string;
      drift_detected: boolean;
      drift_amount: string;
      trial_balance_ok: boolean;
    }>('/reconciliation/eod-settlement', {
      method: 'POST',
    }),

  approveSuggested: (exceptionId: string, notes?: string) =>
    apiRequest<ReconciliationExceptionItem>(
      `/reconciliation/exceptions/${exceptionId}/approve-suggested`,
      {
        method: 'POST',
        body: JSON.stringify({ notes: notes || undefined }),
      }
    ),

  bulkApprove: (exceptionIds: string[], notes?: string) =>
    apiRequest<BulkApproveResult>('/reconciliation/exceptions/bulk-approve', {
      method: 'POST',
      body: JSON.stringify({ exception_ids: exceptionIds, notes: notes || undefined }),
    }),

  resolveException: (
    exceptionId: string,
    payload: {
      action: 'ALLOCATE_INVOICE' | 'RECORD_CUSTOMER_CREDIT' | 'DISMISS';
      invoice_id?: string | null;
      resolution_notes: string;
    }
  ) =>
    apiRequest<ReconciliationExceptionItem>(
      `/reconciliation/exceptions/${exceptionId}/resolve`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    ),

  splitAllocate: (
    exceptionId: string,
    payload: {
      allocations: Array<{ invoice_id: string; amount: string }>;
      record_remaining_as_credit: boolean;
      notes: string;
    }
  ) =>
    apiRequest<SplitAllocateResult>(
      `/reconciliation/exceptions/${exceptionId}/split-allocate`,
      {
        method: 'POST',
        body: JSON.stringify(payload),
      }
    ),
};
