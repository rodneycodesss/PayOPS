import React, { useEffect, useState } from 'react';
import {
  CheckCircle2,
  RefreshCw,
  RotateCcw,
  FileCheck2,
  X,
} from 'lucide-react';
import { useAuth } from '../features/auth/AuthContext';
import { apiRequest } from '../services/api';

interface TaxSubmission {
  id: string;
  invoice_id: string;
  invoice_number?: string | null;
  provider: string;
  adapter_mode?: string;
  status: string;
  attempt_count?: number;
  max_attempts?: number;
  control_number?: string | null;
  qr_code_url?: string | null;
  error_message?: string | null;
  submitted_at: string;
}

interface EtimsSummary {
  adapter_mode: string;
  adapter_class: string;
  is_live_configured: boolean;
  pending_queue: number;
  retrying: number;
  failed_or_rejected: number;
  manually_recorded: number;
  kra_accepted: number;
  eligible_unqueued_invoices: number;
}

interface InvoiceRow {
  id: string;
  invoice_number: string;
  status: string;
  etims_status: string;
  total_amount: string;
  manual_recording_ref?: string | null;
  etims_control_number?: string | null;
  created_at: string;
}

export const EtimsPage: React.FC = () => {
  const { isTestAccount } = useAuth();
  const [summary, setSummary] = useState<EtimsSummary | null>(null);
  const [submissions, setSubmissions] = useState<TaxSubmission[]>([]);
  const [pendingInvoices, setPendingInvoices] = useState<InvoiceRow[]>([]);
  const [isLoading, setIsLoading] = useState(true);
  const [isSyncing, setIsSyncing] = useState(false);
  const [hasRealData, setHasRealData] = useState(false);
  const [toastMessage, setToastMessage] = useState<string | null>(null);

  // Manual Record modal state
  const [recordInvoiceId, setRecordInvoiceId] = useState<string | null>(null);
  const [recordInvoiceLabel, setRecordInvoiceLabel] = useState<string>('');
  const [manualRef, setManualRef] = useState('');
  const [manualNotes, setManualNotes] = useState('');
  const [isSubmittingManual, setIsSubmittingManual] = useState(false);

  const showToast = (msg: string) => {
    setToastMessage(msg);
    setTimeout(() => setToastMessage(null), 4000);
  };

  const illustrativeSubmissions: TaxSubmission[] = [
    {
      id: 'sub-001',
      invoice_id: 'INV-0043',
      invoice_number: 'INV-0043',
      provider: 'ManualReviewTaxAdapter',
      adapter_mode: 'MANUAL',
      status: 'MANUALLY_RECORDED',
      control_number: 'KRA-PHY-2026-0043',
      submitted_at: new Date(Date.now() - 3600000 * 4).toISOString(),
    },
    {
      id: 'sub-002',
      invoice_id: 'INV-0041',
      invoice_number: 'INV-0041',
      provider: 'ManualReviewTaxAdapter',
      adapter_mode: 'MANUAL',
      status: 'MANUALLY_RECORDED',
      control_number: 'INTERNAL-VOUCHER-089',
      submitted_at: new Date(Date.now() - 3600000 * 24).toISOString(),
    },
  ];

  const loadTaxData = async () => {
    setIsLoading(true);
    try {
      const [sumRes, subRes, invRes] = await Promise.allSettled([
        apiRequest<EtimsSummary>('/tax/etims/summary'),
        apiRequest<TaxSubmission[]>('/tax/submissions'),
        apiRequest<InvoiceRow[]>('/invoices/'),
      ]);

      if (sumRes.status === 'fulfilled') setSummary(sumRes.value);
      const realSubs = subRes.status === 'fulfilled' ? subRes.value : [];
      const realInvs = invRes.status === 'fulfilled' ? invRes.value : [];

      const awaitingManual = realInvs.filter(
        (i) =>
          ['ISSUED_INTERNAL', 'PARTIALLY_PAID', 'PAID'].includes(i.status) &&
          !['MANUALLY_RECORDED', 'ACCEPTED'].includes(i.etims_status)
      );
      setPendingInvoices(awaitingManual);

      if (realSubs.length > 0 || realInvs.length > 0) {
        setHasRealData(true);
        setSubmissions(realSubs);
      } else {
        setHasRealData(false);
        setSubmissions(isTestAccount ? illustrativeSubmissions : []);
      }
    } catch {
      setHasRealData(false);
      setSubmissions(isTestAccount ? illustrativeSubmissions : []);
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    loadTaxData();
  }, [isTestAccount]);

  const handleEnqueueAndProcess = async () => {
    try {
      setIsSyncing(true);
      const enq = await apiRequest<{ enqueued: number }>('/tax/etims/queue/enqueue', {
        method: 'POST',
      });
      await apiRequest('/tax/etims/queue/process', { method: 'POST' });
      await loadTaxData();
      showToast(`eTIMS queue synchronized (${enq.enqueued} newly queued).`);
    } catch (err: any) {
      showToast(err.message || 'Failed to sync eTIMS queue.');
    } finally {
      setIsSyncing(false);
    }
  };

  const handleRetrySubmission = async (subId: string) => {
    try {
      await apiRequest(`/tax/etims/submissions/${subId}/retry`, { method: 'POST' });
      await loadTaxData();
      showToast('eTIMS submission re-queued and processed.');
    } catch (err: any) {
      showToast(err.message || 'Retry failed.');
    }
  };

  const handleManualRecordSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!recordInvoiceId || !manualRef.trim()) return;
    try {
      setIsSubmittingManual(true);
      await apiRequest(`/invoices/${recordInvoiceId}/etims/manual-record`, {
        method: 'POST',
        body: JSON.stringify({
          manual_recording_ref: manualRef.trim(),
          manual_notes: manualNotes.trim() || 'Recorded via external KRA eTIMS portal',
        }),
      });
      setRecordInvoiceId(null);
      setManualRef('');
      setManualNotes('');
      await loadTaxData();
      showToast('Manual KRA eTIMS reference recorded cleanly.');
    } catch (err: any) {
      showToast(err.message || 'Failed to save manual reference.');
    } finally {
      setIsSubmittingManual(false);
    }
  };

  const showIllustrativeBadge = isTestAccount && !hasRealData;

  return (
    <div className="space-y-6 max-w-7xl mx-auto font-sans">
      {toastMessage && (
        <div className="fixed top-5 right-5 z-50 flex items-center space-x-2 bg-emerald-600 text-white px-4 py-3 rounded-2xl shadow-xl text-xs font-semibold">
          <CheckCircle2 className="w-4 h-4" />
          <span>{toastMessage}</span>
        </div>
      )}

      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
        <div>
          <h1 className="text-3xl font-extrabold text-slate-950 tracking-tight">eTIMS Compliance</h1>
          <p className="text-sm text-slate-500 mt-1">
            KRA eTIMS queue, OSCU/VSCU adapter status, and immutable compliance audit log.
          </p>
        </div>

        <div className="flex items-center space-x-3">
          {showIllustrativeBadge && (
            <span className="px-3 py-1.5 rounded-full bg-slate-200/80 text-slate-700 text-xs font-medium">
              Illustrative data
            </span>
          )}
          <button
            type="button"
            disabled={isSyncing}
            onClick={handleEnqueueAndProcess}
            className="px-4 py-2.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold flex items-center space-x-1.5 shadow-sm"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isSyncing ? 'animate-spin' : ''}`} />
            <span>{isSyncing ? 'Syncing Queue...' : 'Sync Issued Invoices to Queue'}</span>
          </button>
        </div>
      </div>

      {/* Compliance Rule Banner */}
      <div className="p-5 rounded-3xl bg-[#EBF7FD] border border-[#BAE3F7] text-[#0369A1] text-xs leading-relaxed space-y-1">
        <div className="font-bold text-sm text-[#0284C7]">Section 2 Rule 9 Invariant</div>
        <p className="text-slate-700">
          No invoice is ever stamped as "Accepted by KRA" without an authentic cryptographic provider response.
          In Manual Review mode, finance staff record external KRA portal references and invoices remain labeled
          <strong> "MANUALLY_RECORDED"</strong> across all reports and PDF exports. Configured OSCU/VSCU adapters plug into the same queue interface without invoice code changes.
        </p>
      </div>

      {/* 4 Metric Cards */}
      <div className="grid grid-cols-1 md:grid-cols-4 gap-5">
        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Active Tax Adapter</div>
          <div className="text-lg font-bold text-slate-900 mt-2 font-mono">
            {summary?.adapter_class || 'ManualReviewTaxAdapter'}
          </div>
          <div className="text-xs text-emerald-600 font-medium mt-1">
            Mode: {summary?.adapter_mode || 'MANUAL'}{' '}
            {summary?.adapter_mode !== 'MANUAL'
              ? summary?.is_live_configured
                ? '(Live Configured)'
                : '(Awaiting Credentials)'
              : '(OSCU/VSCU Ready)'}
          </div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Queued / Pending</div>
          <div className="text-3xl font-extrabold text-amber-600 mt-2">
            {(summary?.pending_queue ?? 0) + (summary?.retrying ?? 0)}
          </div>
          <div className="text-xs text-slate-500 mt-1">
            {summary?.eligible_unqueued_invoices ?? 0} issued awaiting enqueue
          </div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Manually Recorded</div>
          <div className="text-3xl font-extrabold text-slate-950 mt-2">
            {summary?.manually_recorded ?? (showIllustrativeBadge ? 4 : 0)}
          </div>
          <div className="text-xs text-slate-500 mt-1">External portal reference verified</div>
        </div>

        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Direct KRA Accepted</div>
          <div className="text-3xl font-extrabold text-slate-900 mt-2">
            {summary?.kra_accepted ?? 0}
          </div>
          <div className="text-xs text-slate-400 mt-1">Zero synthetic control numbers</div>
        </div>
      </div>

      {/* Invoices awaiting eTIMS compliance action */}
      {pendingInvoices.length > 0 && (
        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-4">
          <h2 className="text-base font-bold text-slate-950">
            Issued Invoices Pending KRA Portal Reference ({pendingInvoices.length})
          </h2>
          <div className="overflow-x-auto text-xs">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-slate-100 text-slate-400">
                  <th className="pb-3 font-normal">Invoice #</th>
                  <th className="pb-3 font-normal">Amount (KES)</th>
                  <th className="pb-3 font-normal">eTIMS Status</th>
                  <th className="pb-3 font-normal text-right">Action</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100">
                {pendingInvoices.map((inv) => (
                  <tr key={inv.id}>
                    <td className="py-3 font-mono font-bold text-slate-900">{inv.invoice_number}</td>
                    <td className="py-3 font-mono">{Number(inv.total_amount).toLocaleString()}</td>
                    <td className="py-3">
                      <span className="px-2.5 py-0.5 rounded-full bg-amber-100 text-amber-800 font-semibold text-[11px]">
                        {inv.etims_status}
                      </span>
                    </td>
                    <td className="py-3 text-right">
                      <button
                        type="button"
                        onClick={() => {
                          setRecordInvoiceId(inv.id);
                          setRecordInvoiceLabel(inv.invoice_number);
                        }}
                        className="px-3 py-1.5 rounded-lg bg-[#080D18] text-white font-semibold inline-flex items-center space-x-1"
                      >
                        <FileCheck2 className="w-3.5 h-3.5" />
                        <span>Record KRA Portal Ref</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Submissions & Queue Table */}
      <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm">
        <div className="flex items-center justify-between mb-4">
          <h2 className="text-base font-bold text-slate-950">eTIMS Submission Queue &amp; Audit Log</h2>
          {isLoading && <span className="text-xs text-slate-400">Refreshing...</span>}
        </div>

        <div className="overflow-x-auto text-sm">
          <table className="w-full text-left">
            <thead>
              <tr className="border-b border-slate-100 text-xs text-slate-400 font-medium">
                <th className="pb-4 font-normal">Invoice Reference</th>
                <th className="pb-4 font-normal">Adapter / Mode</th>
                <th className="pb-4 font-normal">Control / Portal Ref</th>
                <th className="pb-4 font-normal">Attempts</th>
                <th className="pb-4 font-normal">Timestamp</th>
                <th className="pb-4 font-normal">Status</th>
                <th className="pb-4 font-normal text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 text-slate-800 text-xs">
              {submissions.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-12 text-center text-slate-400">
                    No eTIMS queue items or submissions recorded yet.
                  </td>
                </tr>
              ) : (
                submissions.map((s) => (
                  <tr key={s.id} className="hover:bg-slate-50/60 transition">
                    <td className="py-4 font-mono font-bold text-slate-900">
                      {s.invoice_number || s.invoice_id.slice(0, 10)}
                    </td>
                    <td className="py-4 font-mono text-slate-600">
                      {s.provider} {s.adapter_mode ? `(${s.adapter_mode})` : ''}
                    </td>
                    <td className="py-4 font-mono text-slate-700">
                      {s.control_number || '—'}
                      {s.error_message && (
                        <div className="text-[11px] text-rose-600 mt-0.5 max-w-xs truncate">
                          {s.error_message}
                        </div>
                      )}
                    </td>
                    <td className="py-4 font-mono text-slate-500">
                      {s.attempt_count ?? 0}/{s.max_attempts ?? 5}
                    </td>
                    <td className="py-4 text-slate-500 font-mono">
                      {new Date(s.submitted_at).toLocaleString('en-KE')}
                    </td>
                    <td className="py-4">
                      <span
                        className={`inline-block px-3 py-1 rounded-full text-[11px] font-semibold ${
                          s.status === 'ACCEPTED' || s.status === 'MANUALLY_RECORDED'
                            ? 'bg-emerald-100 text-emerald-800'
                            : s.status === 'FAILED' || s.status === 'REJECTED'
                            ? 'bg-rose-100 text-rose-800'
                            : 'bg-amber-100 text-amber-800'
                        }`}
                      >
                        {s.status}
                      </span>
                    </td>
                    <td className="py-4 text-right space-x-2">
                      {['FAILED', 'REJECTED', 'RETRYING'].includes(s.status) && !s.id.startsWith('sub-') && (
                        <button
                          type="button"
                          onClick={() => handleRetrySubmission(s.id)}
                          className="px-2.5 py-1 rounded-lg bg-slate-100 hover:bg-slate-200 text-slate-800 font-semibold inline-flex items-center space-x-1"
                        >
                          <RotateCcw className="w-3 h-3" />
                          <span>Retry</span>
                        </button>
                      )}
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Modal: Manual KRA Portal Reference Entry */}
      {recordInvoiceId && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm">
          <div className="w-full max-w-md bg-white rounded-3xl shadow-2xl p-6 space-y-4">
            <div className="flex items-center justify-between pb-3 border-b border-slate-100">
              <div>
                <h3 className="text-base font-extrabold text-slate-950">
                  Record Manual eTIMS Reference
                </h3>
                <p className="text-xs text-slate-500">Invoice {recordInvoiceLabel}</p>
              </div>
              <button
                type="button"
                onClick={() => setRecordInvoiceId(null)}
                className="p-1 text-slate-400 hover:text-slate-900"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <form onSubmit={handleManualRecordSubmit} className="space-y-4 text-xs">
              <div>
                <label className="block font-semibold text-slate-700 mb-1">
                  External KRA Portal / Receipt Reference
                </label>
                <input
                  type="text"
                  required
                  value={manualRef}
                  onChange={(e) => setManualRef(e.target.value)}
                  placeholder="e.g. KRA-ETIMS-PORTAL-2026-0045"
                  className="w-full px-3 py-2.5 rounded-xl border border-slate-300 font-mono"
                />
              </div>
              <div>
                <label className="block font-semibold text-slate-700 mb-1">Compliance Notes</label>
                <textarea
                  rows={2}
                  value={manualNotes}
                  onChange={(e) => setManualNotes(e.target.value)}
                  placeholder="Filed on KRA eTIMS portal and archived by finance."
                  className="w-full px-3 py-2 rounded-xl border border-slate-300"
                />
              </div>
              <div className="flex justify-end space-x-2">
                <button
                  type="button"
                  onClick={() => setRecordInvoiceId(null)}
                  className="px-4 py-2 rounded-xl border border-slate-200 font-semibold"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={isSubmittingManual}
                  className="px-5 py-2 rounded-xl bg-emerald-600 hover:bg-emerald-700 text-white font-bold"
                >
                  {isSubmittingManual ? 'Recording...' : 'Mark MANUALLY_RECORDED'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}
    </div>
  );
};
