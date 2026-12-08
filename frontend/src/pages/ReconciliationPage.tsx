import React, { useCallback, useEffect, useMemo, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  CheckSquare,
  Clock,
  GitBranch,
  History,
  Layers,
  Loader2,
  Play,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Sparkles,
  Square,
  Trash2,
  XCircle,
} from 'lucide-react';
import {
  OpenInvoiceOption,
  ReconciliationAuditEntry,
  ReconciliationExceptionItem,
  ReconciliationMatchItem,
  ReconciliationMetrics,
  reconciliationApi,
} from '../services/reconciliationApi';

type PrimaryTab = 'queue' | 'matches' | 'audit';
type QueueFilter = 'OPEN' | 'SUGGESTED' | 'UNMATCHED' | 'RESOLVED' | 'ALL';

interface SplitRowDraft {
  key: string;
  invoice_id: string;
  amount: string;
}

const formatKes = (value: string | number | null | undefined): string => {
  const num = Number(value ?? 0);
  if (Number.isNaN(num)) return '0.00';
  return num.toLocaleString('en-KE', { minimumFractionDigits: 2, maximumFractionDigits: 2 });
};

const formatDateTime = (iso: string | null | undefined): string => {
  if (!iso) return '—';
  const dt = new Date(iso);
  if (Number.isNaN(dt.getTime())) return iso;
  return dt.toLocaleString('en-KE', {
    dateStyle: 'medium',
    timeStyle: 'short',
  });
};

const reasonLabel = (reason: string): string => {
  const map: Record<string, string> = {
    SUGGESTED_MATCH: 'Suggested Match',
    AMBIGUOUS_MATCH: 'Ambiguous Match',
    UNMATCHED_PAYMENT: 'Unmatched Payment',
    UNMATCHED_BANK_TX: 'Unmatched Bank Deposit',
    DUPLICATE_PAYMENT: 'Duplicate Payment',
    SETTLEMENT_DRIFT: 'Settlement Drift Alert',
    OVERPAYMENT: 'Overpayment Review',
  };
  return map[reason] || reason.replace(/_/g, ' ');
};

export const ReconciliationPage: React.FC = () => {
  const [activeTab, setActiveTab] = useState<PrimaryTab>('queue');
  const [queueFilter, setQueueFilter] = useState<QueueFilter>('OPEN');

  const [metrics, setMetrics] = useState<ReconciliationMetrics | null>(null);
  const [exceptions, setExceptions] = useState<ReconciliationExceptionItem[]>([]);
  const [matches, setMatches] = useState<ReconciliationMatchItem[]>([]);
  const [auditLogs, setAuditLogs] = useState<ReconciliationAuditEntry[]>([]);
  const [invoices, setInvoices] = useState<OpenInvoiceOption[]>([]);

  const [selectedId, setSelectedId] = useState<string>('');
  const [bulkCheckedIds, setBulkCheckedIds] = useState<string[]>([]);
  const [bulkNotes, setBulkNotes] = useState<string>('');

  const [operatorNotes, setOperatorNotes] = useState<string>('');
  const [invoiceSearch, setInvoiceSearch] = useState<string>('');
  const [manualInvoiceId, setManualInvoiceId] = useState<string>('');

  const [splitMode, setSplitMode] = useState<boolean>(false);
  const [splitRows, setSplitRows] = useState<SplitRowDraft[]>([]);
  const [splitCreditRemainder, setSplitCreditRemainder] = useState<boolean>(false);

  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [isBusy, setIsBusy] = useState<boolean>(false);
  const [errorBanner, setErrorBanner] = useState<string | null>(null);
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  const showToast = (msg: string) => {
    setToastMessage(msg);
    setTimeout(() => setToastMessage(null), 5000);
  };

  const loadAll = useCallback(async (filter: QueueFilter = queueFilter) => {
    setIsLoading(true);
    setErrorBanner(null);
    const backendFilter = filter === 'UNMATCHED' ? 'OPEN' : filter;

    try {
      const [metricsRes, exRes, invRes, matchesRes, auditRes] = await Promise.allSettled([
        reconciliationApi.getMetrics(),
        reconciliationApi.listExceptions(backendFilter),
        reconciliationApi.listInvoices(),
        reconciliationApi.listMatches(),
        reconciliationApi.listAuditTrail(),
      ]);

      if (metricsRes.status === 'fulfilled') setMetrics(metricsRes.value);
      if (invRes.status === 'fulfilled') setInvoices(invRes.value);
      if (matchesRes.status === 'fulfilled') setMatches(matchesRes.value);
      if (auditRes.status === 'fulfilled') setAuditLogs(auditRes.value);

      if (exRes.status === 'fulfilled') {
        const rawList = exRes.value;
        const filteredList =
          filter === 'UNMATCHED'
            ? rawList.filter((item) => item.outcome !== 'SUGGESTED')
            : rawList;

        setExceptions(filteredList);
        setBulkCheckedIds((prev) =>
          prev.filter((id) =>
            filteredList.some((item) => item.id === id && item.status === 'OPEN' && item.suggested_invoice_id)
          )
        );
        if (filteredList.length > 0) {
          setSelectedId((prev) => (filteredList.some((x) => x.id === prev) ? prev : filteredList[0].id));
        } else {
          setSelectedId('');
        }
      } else {
        setErrorBanner(exRes.reason?.message || 'Unable to load reconciliation queue.');
      }
    } finally {
      setIsLoading(false);
    }
  }, [queueFilter]);

  useEffect(() => {
    loadAll(queueFilter);
  }, [queueFilter, loadAll]);

  const selectedItem = useMemo(
    () => exceptions.find((item) => item.id === selectedId) || null,
    [exceptions, selectedId]
  );

  // Reset per-exception form drafts when switching selected item
  useEffect(() => {
    setOperatorNotes('');
    setInvoiceSearch('');
    setManualInvoiceId('');
    setSplitMode(false);
    setSplitCreditRemainder(false);
    if (selectedItem?.payment_unallocated_amount) {
      setSplitRows([
        {
          key: `${selectedItem.id}-1`,
          invoice_id: selectedItem.suggested_invoice_id || '',
          amount: String(selectedItem.payment_unallocated_amount),
        },
      ]);
    } else {
      setSplitRows([]);
    }
  }, [selectedItem?.id]);

  const openInvoices = useMemo(
    () =>
      invoices.filter(
        (inv) =>
          inv.status !== 'PAID' &&
          inv.status !== 'CANCELLED' &&
          Number(inv.balance_due) > 0
      ),
    [invoices]
  );

  const filteredOpenInvoices = useMemo(() => {
    const q = invoiceSearch.trim().toLowerCase();
    if (!q) return openInvoices;
    return openInvoices.filter(
      (inv) =>
        inv.invoice_number.toLowerCase().includes(q) ||
        (inv.customer_name || '').toLowerCase().includes(q)
    );
  }, [openInvoices, invoiceSearch]);

  const bulkEligible = useMemo(
    () => exceptions.filter((item) => item.status === 'OPEN' && Boolean(item.suggested_invoice_id)),
    [exceptions]
  );

  const splitTotal = useMemo(
    () =>
      splitRows.reduce((sum, r) => {
        const val = Number(r.amount);
        return sum + (Number.isFinite(val) && val > 0 ? val : 0);
      }, 0),
    [splitRows]
  );

  const handleRunAutoReconcile = async () => {
    setIsBusy(true);
    setErrorBanner(null);
    try {
      const res = await reconciliationApi.triggerRun(3);
      showToast(
        `Reconciliation run completed: ${res.matched_count} matched, ${res.exception_count} open exceptions.`
      );
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'Failed to trigger reconciliation run.');
    } finally {
      setIsBusy(false);
    }
  };

  const handleEodDriftCheck = async () => {
    setIsBusy(true);
    setErrorBanner(null);
    try {
      const res = await reconciliationApi.triggerEodSettlement();
      if (res.drift_detected) {
        showToast(`EOD check flagged drift of KSh ${formatKes(res.drift_amount)}. Added to exceptions.`);
      } else {
        showToast('EOD 3-way settlement balanced cleanly with zero drift.');
      }
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'EOD settlement check failed.');
    } finally {
      setIsBusy(false);
    }
  };

  const handleApproveSuggested = async (item: ReconciliationExceptionItem) => {
    setIsBusy(true);
    setErrorBanner(null);
    try {
      const noteToSend =
        operatorNotes.trim().length >= 3
          ? operatorNotes.trim()
          : `Approved suggested match to ${item.suggested_invoice_number || 'invoice'}`;
      await reconciliationApi.approveSuggested(item.id, noteToSend);
      showToast(`Approved match for ${item.payment_reference || item.id.slice(0, 8)} and posted to GL.`);
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'Approval failed.');
    } finally {
      setIsBusy(false);
    }
  };

  const handleBulkApprove = async () => {
    if (bulkCheckedIds.length === 0) return;
    setIsBusy(true);
    setErrorBanner(null);
    try {
      const res = await reconciliationApi.bulkApprove(
        bulkCheckedIds,
        bulkNotes.trim().length >= 3 ? bulkNotes.trim() : undefined
      );
      showToast(
        `Bulk approve finished: ${res.approved_count} allocated${
          res.failed_count > 0 ? `, ${res.failed_count} skipped` : ''
        }.`
      );
      setBulkCheckedIds([]);
      setBulkNotes('');
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'Bulk approval failed.');
    } finally {
      setIsBusy(false);
    }
  };

  const handleResolveAction = async (
    action: 'ALLOCATE_INVOICE' | 'RECORD_CUSTOMER_CREDIT' | 'DISMISS',
    targetInvoiceId?: string
  ) => {
    if (!selectedItem) return;
    const invId = targetInvoiceId || manualInvoiceId;
    if (action === 'ALLOCATE_INVOICE' && !invId) {
      setErrorBanner('Please select an open invoice before allocating.');
      return;
    }

    const defaultNotes: Record<string, string> = {
      ALLOCATE_INVOICE: `Manual match for ${selectedItem.payment_reference || selectedItem.id.slice(0, 8)}`,
      RECORD_CUSTOMER_CREDIT: `Recorded unallocated receipt ${selectedItem.payment_reference || ''} as customer credit`,
      DISMISS: '',
    };
    const finalNotes = operatorNotes.trim() || defaultNotes[action];
    if (finalNotes.length < 3) {
      setErrorBanner('Please enter at least 3 characters in Operator Notes explaining this decision.');
      return;
    }

    setIsBusy(true);
    setErrorBanner(null);
    try {
      await reconciliationApi.resolveException(selectedItem.id, {
        action,
        invoice_id: action === 'ALLOCATE_INVOICE' ? invId : null,
        resolution_notes: finalNotes,
      });
      showToast(`Exception resolved (${action.replace(/_/g, ' ').toLowerCase()}) and audited.`);
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'Resolution failed.');
    } finally {
      setIsBusy(false);
    }
  };

  const handleSubmitSplit = async () => {
    if (!selectedItem) return;
    const validRows = splitRows.filter((r) => r.invoice_id && Number(r.amount) > 0);
    if (validRows.length === 0) {
      setErrorBanner('Add at least one invoice and positive amount to post a split allocation.');
      return;
    }
    const notes = operatorNotes.trim();
    if (notes.length < 3) {
      setErrorBanner('Enter audit notes (at least 3 characters) before posting a split payment.');
      return;
    }

    setIsBusy(true);
    setErrorBanner(null);
    try {
      const res = await reconciliationApi.splitAllocate(selectedItem.id, {
        allocations: validRows.map((r) => ({
          invoice_id: r.invoice_id,
          amount: Number(r.amount).toFixed(2),
        })),
        record_remaining_as_credit: splitCreditRemainder,
        notes,
      });
      showToast(
        `Split payment posted across ${res.allocations_created} invoice(s) totaling KSh ${formatKes(
          res.total_allocated
        )}.`
      );
      await loadAll(queueFilter);
    } catch (err: any) {
      setErrorBanner(err.message || 'Split allocation failed.');
    } finally {
      setIsBusy(false);
    }
  };

  const toggleBulkCheck = (id: string) => {
    setBulkCheckedIds((prev) =>
      prev.includes(id) ? prev.filter((item) => item !== id) : [...prev, id]
    );
  };

  const toggleSelectAllBulk = () => {
    if (bulkCheckedIds.length === bulkEligible.length && bulkEligible.length > 0) {
      setBulkCheckedIds([]);
    } else {
      setBulkCheckedIds(bulkEligible.map((e) => e.id));
    }
  };

  const addSplitRow = () => {
    setSplitRows((prev) => [
      ...prev,
      {
        key: `${Date.now()}-${prev.length + 1}`,
        invoice_id: '',
        amount: '',
      },
    ]);
  };

  const removeSplitRow = (key: string) => {
    setSplitRows((prev) => prev.filter((r) => r.key !== key));
  };

  return (
    <div className="space-y-6 max-w-7xl mx-auto font-sans">
      {toastMessage && (
        <div className="fixed top-5 right-5 z-50 flex items-center space-x-2 bg-emerald-600 text-white px-4 py-3 rounded-2xl shadow-xl text-xs font-semibold">
          <CheckCircle2 className="w-4 h-4 shrink-0" />
          <span>{toastMessage}</span>
        </div>
      )}

      {/* Header + Actions */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-3xl font-extrabold text-slate-950 tracking-tight">
            Reconciliation & Exceptions
          </h1>
          <p className="text-sm text-slate-500 mt-1">
            Review suggested matches, resolve unmatched receipts, split payments, and audit GL postings.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2.5">
          <button
            onClick={() => loadAll(queueFilter)}
            disabled={isLoading || isBusy}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-slate-700 text-xs font-semibold transition disabled:opacity-50"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
            Refresh
          </button>
          <button
            onClick={handleEodDriftCheck}
            disabled={isBusy}
            className="inline-flex items-center gap-1.5 px-3.5 py-2 rounded-xl border border-slate-200 bg-white hover:bg-slate-50 text-slate-800 text-xs font-semibold transition disabled:opacity-50"
          >
            <ShieldCheck className="w-3.5 h-3.5 text-emerald-600" />
            EOD Drift Check
          </button>
          <button
            onClick={handleRunAutoReconcile}
            disabled={isBusy}
            className="inline-flex items-center gap-1.5 px-4 py-2 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold transition shadow-sm disabled:opacity-50"
          >
            {isBusy ? <Loader2 className="w-3.5 h-3.5 animate-spin" /> : <Play className="w-3.5 h-3.5" />}
            Run Auto-Reconcile
          </button>
        </div>
      </div>

      {errorBanner && (
        <div className="p-4 rounded-2xl bg-rose-50 border border-rose-200 text-rose-800 text-xs font-medium flex items-center justify-between">
          <div className="flex items-center gap-2">
            <AlertTriangle className="w-4 h-4 shrink-0 text-rose-600" />
            <span>{errorBanner}</span>
          </div>
          <button onClick={() => setErrorBanner(null)} className="text-rose-600 hover:text-rose-800 font-bold">
            Dismiss
          </button>
        </div>
      )}

      {/* Observability KPI Row */}
      <div className="grid grid-cols-2 lg:grid-cols-5 gap-4">
        <div className="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            Auto-Match Rate
          </span>
          <div className="mt-1 text-2xl font-extrabold text-slate-950">
            {metrics ? `${metrics.auto_match_rate_pct.toFixed(1)}%` : '—'}
          </div>
          <div className="text-xs text-slate-500 mt-0.5">
            {metrics ? `${metrics.auto_matched_count} of ${metrics.total_settled_payments} settled` : 'Loading...'}
          </div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            Suggested Approvals
          </span>
          <div className="mt-1 text-2xl font-extrabold text-amber-600">
            {metrics ? metrics.suggested_count : '—'}
          </div>
          <div className="text-xs text-slate-500 mt-0.5">One-click human review</div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            Open Exceptions
          </span>
          <div className="mt-1 text-2xl font-extrabold text-slate-950">
            {metrics ? metrics.open_exceptions_count : '—'}
          </div>
          <div className="text-xs text-slate-500 mt-0.5">
            {metrics ? `${metrics.unreconciled_bank_transactions} unlinked bank CSV rows` : 'Loading...'}
          </div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            Avg Time To Match
          </span>
          <div className="mt-1 text-2xl font-extrabold text-slate-950">
            {metrics && metrics.avg_time_to_match_seconds !== null
              ? `${Math.round(metrics.avg_time_to_match_seconds)}s`
              : '—'}
          </div>
          <div className="text-xs text-slate-500 mt-0.5">Settlement to GL posting</div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm col-span-2 lg:col-span-1">
          <span className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
            General Ledger
          </span>
          <div className="mt-1.5 flex items-center gap-2">
            {metrics ? (
              metrics.ledger_balanced ? (
                <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-emerald-50 text-emerald-700 text-xs font-bold border border-emerald-200">
                  <CheckCircle2 className="w-3.5 h-3.5" />
                  Debits = Credits
                </span>
              ) : (
                <span className="inline-flex items-center gap-1.5 px-2.5 py-1 rounded-full bg-rose-50 text-rose-700 text-xs font-bold border border-rose-200">
                  <XCircle className="w-3.5 h-3.5" />
                  Trial Balance Drift
                </span>
              )
            ) : (
              '—'
            )}
          </div>
          <div className="text-xs text-slate-500 mt-1.5">Immutable double-entry</div>
        </div>
      </div>

      {/* Primary View Tabs */}
      <div className="flex items-center gap-2 border-b border-slate-200 pb-2">
        <button
          onClick={() => setActiveTab('queue')}
          className={`px-4 py-2 rounded-xl text-xs font-bold transition inline-flex items-center gap-1.5 ${
            activeTab === 'queue'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:bg-slate-100'
          }`}
        >
          <AlertTriangle className="w-3.5 h-3.5" />
          Exception Queue ({metrics?.open_exceptions_count ?? exceptions.length})
        </button>
        <button
          onClick={() => setActiveTab('matches')}
          className={`px-4 py-2 rounded-xl text-xs font-bold transition inline-flex items-center gap-1.5 ${
            activeTab === 'matches'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:bg-slate-100'
          }`}
        >
          <Layers className="w-3.5 h-3.5" />
          Matched History ({matches.length})
        </button>
        <button
          onClick={() => setActiveTab('audit')}
          className={`px-4 py-2 rounded-xl text-xs font-bold transition inline-flex items-center gap-1.5 ${
            activeTab === 'audit'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:bg-slate-100'
          }`}
        >
          <History className="w-3.5 h-3.5" />
          Audit Trail ({auditLogs.length})
        </button>
      </div>

      {/* TAB 1: EXCEPTION QUEUE WORKFLOW */}
      {activeTab === 'queue' && (
        <div className="space-y-4">
          {/* Filter + Bulk Action Bar */}
          <div className="flex flex-col md:flex-row md:items-center md:justify-between gap-3 bg-white border border-slate-200/80 rounded-2xl p-4 shadow-sm">
            <div className="flex flex-wrap items-center gap-1.5">
              {(
                [
                  ['OPEN', 'All Open'],
                  ['SUGGESTED', 'Suggested Matches'],
                  ['UNMATCHED', 'Unmatched Only'],
                  ['RESOLVED', 'Resolved'],
                  ['ALL', 'All History'],
                ] as [QueueFilter, string][]
              ).map(([key, label]) => (
                <button
                  key={key}
                  onClick={() => setQueueFilter(key)}
                  className={`px-3 py-1.5 rounded-xl text-xs font-semibold transition ${
                    queueFilter === key
                      ? 'bg-slate-900 text-white'
                      : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                  }`}
                >
                  {label}
                </button>
              ))}
            </div>

            {bulkEligible.length > 0 && (
              <div className="flex flex-wrap items-center gap-2">
                <button
                  onClick={toggleSelectAllBulk}
                  className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl border border-slate-200 text-xs font-semibold text-slate-700 hover:bg-slate-50"
                >
                  {bulkCheckedIds.length === bulkEligible.length ? (
                    <CheckSquare className="w-3.5 h-3.5 text-emerald-600" />
                  ) : (
                    <Square className="w-3.5 h-3.5 text-slate-400" />
                  )}
                  Select Suggested ({bulkEligible.length})
                </button>
                <input
                  type="text"
                  value={bulkNotes}
                  onChange={(e) => setBulkNotes(e.target.value)}
                  placeholder="Optional bulk approval note..."
                  className="px-3 py-1.5 rounded-xl border border-slate-200 text-xs w-48 focus:outline-none focus:ring-2 focus:ring-slate-900"
                />
                <button
                  onClick={handleBulkApprove}
                  disabled={bulkCheckedIds.length === 0 || isBusy}
                  className="inline-flex items-center gap-1.5 px-3.5 py-1.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold transition disabled:opacity-40"
                >
                  <Sparkles className="w-3.5 h-3.5" />
                  Bulk Approve ({bulkCheckedIds.length})
                </button>
              </div>
            )}
          </div>

          {/* Master-Detail Split */}
          <div className="grid grid-cols-1 lg:grid-cols-12 gap-6 items-start">
            {/* Left Queue Column */}
            <div className="lg:col-span-5 bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm space-y-3">
              <div className="flex items-center justify-between pb-2 border-b border-slate-100">
                <h2 className="text-sm font-bold text-slate-900">Exception Queue</h2>
                <span className="px-2.5 py-0.5 rounded-full bg-slate-100 text-slate-700 text-xs font-semibold">
                  {exceptions.length} items
                </span>
              </div>

              {isLoading ? (
                <div className="py-12 text-center text-xs text-slate-400 flex flex-col items-center gap-2">
                  <Loader2 className="w-5 h-5 animate-spin" />
                  Loading exceptions...
                </div>
              ) : exceptions.length === 0 ? (
                <div className="py-12 text-center text-xs text-slate-400 space-y-2">
                  <CheckCircle2 className="w-7 h-7 text-emerald-500 mx-auto" />
                  <div className="font-semibold text-slate-700">Queue is clear</div>
                  <div>No exceptions match the current filter.</div>
                </div>
              ) : (
                <div className="space-y-2.5 max-h-[640px] overflow-y-auto pr-1">
                  {exceptions.map((item) => {
                    const isSelected = item.id === selectedItem?.id;
                    const displayAmount = item.payment_amount ?? item.bank_tx_amount;
                    const displayRef =
                      item.payment_reference || item.bank_tx_reference || item.id.slice(0, 10).toUpperCase();
                    const isBulkEligible = item.status === 'OPEN' && Boolean(item.suggested_invoice_id);
                    const isChecked = bulkCheckedIds.includes(item.id);
                    const pct =
                      item.confidence_score !== null && item.confidence_score !== undefined
                        ? Math.round(Number(item.confidence_score) * 100)
                        : null;

                    return (
                      <div
                        key={item.id}
                        className={`p-4 rounded-2xl border transition cursor-pointer ${
                          isSelected
                            ? 'bg-[#080D18] text-white border-[#080D18] shadow-md'
                            : 'bg-slate-50/80 hover:bg-slate-100 text-slate-800 border-slate-200/70'
                        }`}
                        onClick={() => setSelectedId(item.id)}
                      >
                        <div className="flex items-start justify-between gap-2">
                          <div className="flex items-center gap-2.5 min-w-0">
                            {isBulkEligible && (
                              <button
                                type="button"
                                onClick={(e) => {
                                  e.stopPropagation();
                                  toggleBulkCheck(item.id);
                                }}
                                className="shrink-0"
                                title="Select for bulk approval"
                              >
                                {isChecked ? (
                                  <CheckSquare
                                    className={`w-4 h-4 ${isSelected ? 'text-emerald-400' : 'text-emerald-600'}`}
                                  />
                                ) : (
                                  <Square
                                    className={`w-4 h-4 ${isSelected ? 'text-slate-400' : 'text-slate-400'}`}
                                  />
                                )}
                              </button>
                            )}
                            <div className="min-w-0">
                              <div className="font-mono font-bold text-xs truncate">{displayRef}</div>
                              <div
                                className={`text-[11px] truncate mt-0.5 ${
                                  isSelected ? 'text-slate-300' : 'text-slate-500'
                                }`}
                              >
                                {item.payment_provider || (item.bank_transaction_id ? 'BANK CSV' : 'SYSTEM')} ·{' '}
                                {reasonLabel(item.reason)}
                              </div>
                            </div>
                          </div>

                          <div className="text-right shrink-0">
                            <div className="font-mono font-bold text-sm">
                              {displayAmount !== null && displayAmount !== undefined
                                ? `KSh ${formatKes(displayAmount)}`
                                : 'System Check'}
                            </div>
                            <div className="flex items-center justify-end gap-1 mt-1">
                              {pct !== null && (
                                <span
                                  className={`px-2 py-0.5 rounded-full text-[10px] font-bold ${
                                    isSelected
                                      ? 'bg-amber-500/20 text-amber-300'
                                      : 'bg-amber-100 text-amber-800'
                                  }`}
                                >
                                  {pct}% match
                                </span>
                              )}
                              <span
                                className={`px-2 py-0.5 rounded-full text-[10px] font-semibold ${
                                  item.status === 'RESOLVED'
                                    ? 'bg-emerald-500/20 text-emerald-400'
                                    : item.status === 'DISMISSED'
                                    ? 'bg-slate-500/20 text-slate-300'
                                    : isSelected
                                    ? 'bg-white/10 text-slate-200'
                                    : 'bg-slate-200 text-slate-700'
                                }`}
                              >
                                {item.status}
                              </span>
                            </div>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              )}
            </div>

            {/* Right Inspection & Action Column */}
            <div className="lg:col-span-7 bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-6">
              {selectedItem ? (
                <>
                  {/* Top Payment Summary */}
                  <div className="flex flex-col sm:flex-row sm:items-start sm:justify-between gap-4 pb-5 border-b border-slate-100">
                    <div>
                      <span className="text-[11px] font-bold uppercase tracking-wider text-slate-400">
                        {selectedItem.payment_id
                          ? 'Unallocated Collection Receipt'
                          : selectedItem.bank_transaction_id
                          ? 'Bank Statement Line'
                          : 'Reconciliation Alert'}
                      </span>
                      <div className="flex flex-wrap items-baseline gap-3 mt-1">
                        <h2 className="text-3xl font-extrabold text-slate-950 font-mono">
                          {selectedItem.payment_amount !== null && selectedItem.payment_amount !== undefined
                            ? `KSh ${formatKes(selectedItem.payment_amount)}`
                            : selectedItem.bank_tx_amount !== null && selectedItem.bank_tx_amount !== undefined
                            ? `KSh ${formatKes(selectedItem.bank_tx_amount)}`
                            : 'Drift Alert'}
                        </h2>
                        {selectedItem.payment_unallocated_amount !== null &&
                          selectedItem.payment_unallocated_amount !== undefined &&
                          Number(selectedItem.payment_unallocated_amount) !== Number(selectedItem.payment_amount) && (
                            <span className="text-xs font-semibold px-2.5 py-1 rounded-full bg-sky-50 text-sky-700 border border-sky-200">
                              KSh {formatKes(selectedItem.payment_unallocated_amount)} unallocated
                            </span>
                          )}
                      </div>
                      <div className="text-xs text-slate-500 mt-1.5 flex flex-wrap gap-x-3 gap-y-1 font-mono">
                        <span>Ref: {selectedItem.payment_reference || selectedItem.bank_tx_reference || '—'}</span>
                        {selectedItem.payment_provider && <span>Via: {selectedItem.payment_provider}</span>}
                        {selectedItem.payment_sender_phone && <span>Phone: {selectedItem.payment_sender_phone}</span>}
                        {selectedItem.payment_account_reference && (
                          <span>Acc Ref: {selectedItem.payment_account_reference}</span>
                        )}
                      </div>
                    </div>

                    <div className="text-xs text-slate-500 shrink-0 text-left sm:text-right">
                      <div className="font-semibold text-slate-700">{reasonLabel(selectedItem.reason)}</div>
                      <div className="mt-0.5">{formatDateTime(selectedItem.created_at)}</div>
                    </div>
                  </div>

                  {/* Diagnostic Banner */}
                  <div className="p-4 rounded-2xl bg-amber-50 border border-amber-200/80 text-amber-900 text-xs leading-relaxed">
                    <span className="font-bold">Diagnostic: </span>
                    {selectedItem.details || 'Requires manual review and allocation.'}
                  </div>

                  {/* Suggested Match Section (with Confidence & Explicit Reasons) */}
                  {selectedItem.suggested_invoice_id && (
                    <div className="p-5 rounded-2xl border-2 border-emerald-200 bg-emerald-50/50 space-y-3">
                      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-3">
                        <div>
                          <div className="flex items-center gap-2">
                            <Sparkles className="w-4 h-4 text-emerald-600" />
                            <span className="text-xs font-extrabold text-emerald-900 uppercase tracking-wide">
                              Suggested Match ({Math.round(Number(selectedItem.confidence_score || 0) * 100)}% confidence)
                            </span>
                            {selectedItem.suggested_rule && (
                              <span className="text-[10px] font-mono px-2 py-0.5 rounded bg-emerald-100 text-emerald-800">
                                {selectedItem.suggested_rule}
                              </span>
                            )}
                          </div>
                          <div className="text-sm font-bold text-slate-900 mt-1.5 font-mono">
                            {selectedItem.suggested_invoice_number || selectedItem.suggested_invoice_id} ·{' '}
                            <span className="font-sans font-semibold text-slate-700">
                              {selectedItem.suggested_customer_name || 'Customer'}
                            </span>{' '}
                            · Balance Due: KSh {formatKes(selectedItem.suggested_invoice_balance_due)}
                          </div>
                        </div>

                        {selectedItem.status === 'OPEN' && (
                          <button
                            onClick={() => handleApproveSuggested(selectedItem)}
                            disabled={isBusy}
                            className="px-4 py-2.5 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white text-xs font-bold shadow-sm transition shrink-0 disabled:opacity-50"
                          >
                            One-Click Approve
                          </button>
                        )}
                      </div>

                      {selectedItem.match_reasons?.reasons && selectedItem.match_reasons.reasons.length > 0 && (
                        <ul className="space-y-1 pt-2 border-t border-emerald-200/60 text-xs text-emerald-900 list-disc list-inside">
                          {selectedItem.match_reasons.reasons.map((r, idx) => (
                            <li key={idx}>{r}</li>
                          ))}
                        </ul>
                      )}
                    </div>
                  )}

                  {selectedItem.status === 'OPEN' ? (
                    <>
                      {/* Operator Audit Notes */}
                      <div className="space-y-1.5">
                        <label className="text-xs font-bold text-slate-700 block">
                          Audit & Resolution Notes
                        </label>
                        <textarea
                          rows={2}
                          value={operatorNotes}
                          onChange={(e) => setOperatorNotes(e.target.value)}
                          placeholder="Document payer confirmation, bank reference verification, or split instructions (recorded in immutable audit log)..."
                          className="w-full px-3.5 py-2.5 rounded-2xl border border-slate-200 text-xs text-slate-800 focus:outline-none focus:ring-2 focus:ring-slate-900"
                        />
                      </div>

                      {/* Manual Match vs Split Payment Toggle */}
                      {selectedItem.payment_id && (
                        <div className="space-y-4">
                          <div className="flex items-center justify-between">
                            <span className="text-xs font-bold text-slate-800 uppercase tracking-wider">
                              {splitMode ? 'Split Payment Across Multiple Invoices' : 'Manual Single-Invoice Match'}
                            </span>
                            <button
                              type="button"
                              onClick={() => setSplitMode((v) => !v)}
                              className="inline-flex items-center gap-1.5 px-3 py-1.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-800 text-xs font-bold transition"
                            >
                              <GitBranch className="w-3.5 h-3.5" />
                              {splitMode ? 'Switch to Single Match' : 'Split Payment Across Invoices'}
                            </button>
                          </div>

                          {!splitMode ? (
                            <div className="p-4 rounded-2xl border border-slate-200/80 space-y-3 bg-slate-50/50">
                              <div className="relative">
                                <Search className="w-3.5 h-3.5 text-slate-400 absolute left-3 top-2.5" />
                                <input
                                  type="text"
                                  value={invoiceSearch}
                                  onChange={(e) => setInvoiceSearch(e.target.value)}
                                  placeholder="Filter open invoices by invoice # or customer..."
                                  className="w-full pl-9 pr-3 py-2 rounded-xl border border-slate-200 bg-white text-xs focus:outline-none focus:ring-2 focus:ring-slate-900"
                                />
                              </div>

                              <div className="max-h-52 overflow-y-auto space-y-2">
                                {filteredOpenInvoices.length === 0 ? (
                                  <div className="py-4 text-center text-xs text-slate-400">
                                    No matching open invoices found.
                                  </div>
                                ) : (
                                  filteredOpenInvoices.map((inv) => {
                                    const checked = manualInvoiceId === inv.id;
                                    return (
                                      <div
                                        key={inv.id}
                                        onClick={() => setManualInvoiceId(inv.id)}
                                        className={`p-3 rounded-xl border flex items-center justify-between cursor-pointer transition ${
                                          checked
                                            ? 'bg-slate-900 text-white border-slate-900'
                                            : 'bg-white hover:bg-slate-50 border-slate-200 text-slate-800'
                                        }`}
                                      >
                                        <div className="text-xs">
                                          <span className="font-mono font-bold">{inv.invoice_number}</span>
                                          <span className="mx-2 opacity-50">·</span>
                                          <span className="font-medium">{inv.customer_name || 'Customer'}</span>
                                        </div>
                                        <div className="flex items-center gap-2">
                                          <span className="font-mono text-xs font-bold">
                                            Due KSh {formatKes(inv.balance_due)}
                                          </span>
                                          <button
                                            type="button"
                                            disabled={isBusy}
                                            onClick={(e) => {
                                              e.stopPropagation();
                                              handleResolveAction('ALLOCATE_INVOICE', inv.id);
                                            }}
                                            className={`px-3 py-1 rounded-lg text-[11px] font-bold transition ${
                                              checked
                                                ? 'bg-emerald-500 text-white hover:bg-emerald-400'
                                                : 'bg-[#080D18] text-white hover:bg-slate-800'
                                            }`}
                                          >
                                            Match
                                          </button>
                                        </div>
                                      </div>
                                    );
                                  })
                                )}
                              </div>
                            </div>
                          ) : (
                            <div className="p-4 rounded-2xl border border-slate-200 bg-slate-50/70 space-y-3">
                              <div className="space-y-2.5">
                                {splitRows.map((row) => (
                                  <div key={row.key} className="grid grid-cols-12 gap-2 items-center">
                                    <select
                                      value={row.invoice_id}
                                      onChange={(e) => {
                                        const invId = e.target.value;
                                        const pickedInv = openInvoices.find((i) => i.id === invId);
                                        setSplitRows((prev) =>
                                          prev.map((r) =>
                                            r.key === row.key
                                              ? {
                                                  ...r,
                                                  invoice_id: invId,
                                                  amount:
                                                    r.amount ||
                                                    (pickedInv ? String(pickedInv.balance_due) : ''),
                                                }
                                              : r
                                          )
                                        );
                                      }}
                                      className="col-span-7 px-3 py-2 rounded-xl border border-slate-200 bg-white text-xs"
                                    >
                                      <option value="">Select open invoice...</option>
                                      {openInvoices.map((inv) => (
                                        <option key={inv.id} value={inv.id}>
                                          {inv.invoice_number} — {inv.customer_name || 'Customer'} (Due KSh{' '}
                                          {formatKes(inv.balance_due)})
                                        </option>
                                      ))}
                                    </select>
                                    <input
                                      type="number"
                                      step="0.01"
                                      min="0.01"
                                      value={row.amount}
                                      onChange={(e) =>
                                        setSplitRows((prev) =>
                                          prev.map((r) =>
                                            r.key === row.key ? { ...r, amount: e.target.value } : r
                                          )
                                        )
                                      }
                                      placeholder="Amount"
                                      className="col-span-4 px-3 py-2 rounded-xl border border-slate-200 bg-white text-xs font-mono"
                                    />
                                    <button
                                      type="button"
                                      onClick={() => removeSplitRow(row.key)}
                                      disabled={splitRows.length <= 1}
                                      className="col-span-1 p-2 rounded-lg text-slate-400 hover:text-rose-600 disabled:opacity-30"
                                      title="Remove split line"
                                    >
                                      <Trash2 className="w-4 h-4" />
                                    </button>
                                  </div>
                                ))}
                              </div>

                              <div className="flex flex-wrap items-center justify-between gap-2 pt-2 border-t border-slate-200 text-xs">
                                <button
                                  type="button"
                                  onClick={addSplitRow}
                                  className="inline-flex items-center gap-1 font-bold text-slate-700 hover:text-slate-950"
                                >
                                  <Plus className="w-3.5 h-3.5" />
                                  Add Invoice Line
                                </button>
                                <div className="font-mono font-bold text-slate-800">
                                  Split Total: KSh {formatKes(splitTotal)} / KSh{' '}
                                  {formatKes(selectedItem.payment_unallocated_amount)}
                                </div>
                              </div>

                              <label className="flex items-center gap-2 text-xs text-slate-700 cursor-pointer">
                                <input
                                  type="checkbox"
                                  checked={splitCreditRemainder}
                                  onChange={(e) => setSplitCreditRemainder(e.target.checked)}
                                  className="rounded border-slate-300"
                                />
                                Record any remaining unallocated balance as customer credit (2110 liability)
                              </label>

                              <button
                                type="button"
                                onClick={handleSubmitSplit}
                                disabled={isBusy}
                                className="w-full py-2.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold transition disabled:opacity-50"
                              >
                                Post Split Payment & Ledger Entry
                              </button>
                            </div>
                          )}
                        </div>
                      )}

                      {/* Bottom Secondary Actions */}
                      <div className="pt-4 border-t border-slate-100 flex flex-wrap items-center justify-between gap-3">
                        <span className="text-[11px] text-slate-400">
                          All actions post atomically and write an immutable audit trail entry.
                        </span>
                        <div className="flex flex-wrap items-center gap-2">
                          {selectedItem.payment_id && (
                            <button
                              type="button"
                              disabled={isBusy}
                              onClick={() => handleResolveAction('RECORD_CUSTOMER_CREDIT')}
                              className="px-3.5 py-2 rounded-xl border border-slate-200 hover:bg-slate-50 text-slate-800 text-xs font-semibold transition disabled:opacity-50"
                            >
                              Credit Customer Balance
                            </button>
                          )}
                          <button
                            type="button"
                            disabled={isBusy}
                            onClick={() => handleResolveAction('DISMISS')}
                            className="px-3.5 py-2 rounded-xl border border-rose-200 bg-rose-50 hover:bg-rose-100 text-rose-700 text-xs font-semibold transition disabled:opacity-50"
                          >
                            Dismiss Exception
                          </button>
                        </div>
                      </div>
                    </>
                  ) : (
                    /* Resolved / Dismissed Read-only Summary */
                    <div className="p-5 rounded-2xl bg-slate-50 border border-slate-200 space-y-2 text-xs">
                      <div className="font-bold text-slate-800">
                        Status: {selectedItem.status} ({formatDateTime(selectedItem.resolved_at)})
                      </div>
                      <div className="text-slate-600">
                        <span className="font-semibold">Resolution Notes:</span>{' '}
                        {selectedItem.resolution_notes || '—'}
                      </div>
                    </div>
                  )}
                </>
              ) : (
                <div className="py-16 text-center text-slate-400 text-sm space-y-2">
                  <CheckCircle2 className="w-8 h-8 text-emerald-500 mx-auto" />
                  <div className="font-semibold text-slate-700">Select an item from the queue</div>
                  <p className="text-xs text-slate-400">
                    Review confidence reasons, manually allocate, split across invoices, or bulk-approve matches.
                  </p>
                </div>
              )}
            </div>
          </div>
        </div>
      )}

      {/* TAB 2: MATCHED LEDGER HISTORY */}
      {activeTab === 'matches' && (
        <div className="bg-white border border-slate-200/80 rounded-3xl shadow-sm overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="bg-slate-50 text-slate-500 uppercase tracking-wider text-[11px] border-b border-slate-200">
                  <th className="py-3.5 px-4 font-bold">Date</th>
                  <th className="py-3.5 px-4 font-bold">Payment Ref</th>
                  <th className="py-3.5 px-4 font-bold">Invoice</th>
                  <th className="py-3.5 px-4 font-bold">Rule / Outcome</th>
                  <th className="py-3.5 px-4 font-bold text-right">Amount</th>
                  <th className="py-3.5 px-4 font-bold text-center">Score</th>
                  <th className="py-3.5 px-4 font-bold">GL Entry</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {matches.length === 0 ? (
                  <tr>
                    <td colSpan={7} className="py-10 text-center text-slate-400">
                      No matched allocations recorded yet.
                    </td>
                  </tr>
                ) : (
                  matches.map((m) => (
                    <tr key={m.id} className="hover:bg-slate-50/70">
                      <td className="py-3.5 px-4 text-slate-600">{formatDateTime(m.created_at)}</td>
                      <td className="py-3.5 px-4 font-mono font-bold text-slate-900">
                        {m.payment_reference || m.payment_id?.slice(0, 10) || '—'}
                      </td>
                      <td className="py-3.5 px-4 font-mono text-slate-800">
                        {m.invoice_number || m.invoice_id?.slice(0, 10) || 'Bank Link'}
                      </td>
                      <td className="py-3.5 px-4">
                        <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-slate-100 text-slate-800">
                          {m.rule_applied}
                        </span>
                        {m.is_late_payment && (
                          <span className="ml-1.5 px-2 py-0.5 rounded-full bg-amber-100 text-amber-800 text-[10px] font-bold">
                            LATE
                          </span>
                        )}
                      </td>
                      <td className="py-3.5 px-4 text-right font-mono font-bold text-slate-900">
                        {m.currency} {formatKes(m.matched_amount)}
                      </td>
                      <td className="py-3.5 px-4 text-center font-mono">
                        {Math.round(Number(m.confidence_score || 1) * 100)}%
                      </td>
                      <td className="py-3.5 px-4 font-mono text-[11px] text-emerald-700">
                        {m.journal_entry_id ? m.journal_entry_id.slice(0, 8) : 'Linked'}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* TAB 3: IMMUTABLE AUDIT TRAIL */}
      {activeTab === 'audit' && (
        <div className="bg-white border border-slate-200/80 rounded-3xl shadow-sm overflow-hidden">
          <div className="overflow-x-auto">
            <table className="w-full text-left border-collapse text-xs">
              <thead>
                <tr className="bg-slate-50 text-slate-500 uppercase tracking-wider text-[11px] border-b border-slate-200">
                  <th className="py-3.5 px-4 font-bold">Timestamp</th>
                  <th className="py-3.5 px-4 font-bold">Actor</th>
                  <th className="py-3.5 px-4 font-bold">Action</th>
                  <th className="py-3.5 px-4 font-bold">Notes & Allocation Details</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {auditLogs.length === 0 ? (
                  <tr>
                    <td colSpan={4} className="py-10 text-center text-slate-400">
                      No reconciliation audit trail entries recorded yet.
                    </td>
                  </tr>
                ) : (
                  auditLogs.map((log) => (
                    <tr key={log.id} className="hover:bg-slate-50/70 align-top">
                      <td className="py-3.5 px-4 text-slate-500 whitespace-nowrap">
                        <span className="inline-flex items-center gap-1">
                          <Clock className="w-3 h-3" />
                          {formatDateTime(log.created_at)}
                        </span>
                      </td>
                      <td className="py-3.5 px-4 font-medium text-slate-800">
                        {log.actor_email || log.actor_id || 'system'}
                      </td>
                      <td className="py-3.5 px-4">
                        <span className="font-mono text-[11px] px-2 py-0.5 rounded bg-slate-100 text-slate-900 font-semibold">
                          {log.action}
                        </span>
                      </td>
                      <td className="py-3.5 px-4 text-slate-600">
                        {log.details?.notes && (
                          <div className="font-medium text-slate-800 mb-1">{log.details.notes}</div>
                        )}
                        <div className="font-mono text-[11px] text-slate-500 break-all">
                          {log.details ? JSON.stringify(log.details) : '—'}
                        </div>
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
};
