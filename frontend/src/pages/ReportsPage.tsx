import React, { useEffect, useState } from 'react';
import {
  Download,
  CheckCircle2,
  Calendar,
  Mail,
  RefreshCw,
  Trash2,
  Send,
  Eye,
  X,
  Plus,
  FileText,
} from 'lucide-react';
import { apiDownload, apiRequest } from '../services/api';

interface ReportCard {
  key: string;
  title: string;
  description: string;
  defaultFormat: 'PDF' | 'CSV';
}

interface DailySummaryData {
  date: string;
  collections_today: string;
  mpesa_total: string;
  bank_total: string;
  reconciled_percentage: string;
  unmatched_exceptions: number;
  etims_status: string;
  transaction_count?: number;
}

interface ReportScheduleItem {
  id: string;
  name: string;
  report_type: string;
  frequency: string;
  export_format: string;
  recipients: string[];
  is_active: boolean;
  last_sent_at?: string | null;
  next_run_at?: string | null;
  last_status?: string | null;
}

interface GeneratedReportItem {
  id: string;
  report_type: string;
  export_format: string;
  period_start?: string | null;
  period_end?: string | null;
  row_count: number;
  status: string;
  delivered_to: string[];
  created_at: string;
}

interface ReportPreviewData {
  title: string;
  period_start: string;
  period_end: string;
  summary: Record<string, string>;
  headers: string[];
  rows: string[][];
  footer_note?: string;
}

export const ReportsPage: React.FC = () => {
  const [toastMessage, setToastMessage] = useState<string | null>(null);
  const [startDate, setStartDate] = useState<string>('');
  const [endDate, setEndDate] = useState<string>('');
  const [dailySummary, setDailySummary] = useState<DailySummaryData | null>(null);
  const [schedules, setSchedules] = useState<ReportScheduleItem[]>([]);
  const [history, setHistory] = useState<GeneratedReportItem[]>([]);
  const [downloadingKey, setDownloadingKey] = useState<string | null>(null);

  // Schedule create modal
  const [isScheduleModalOpen, setIsScheduleModalOpen] = useState(false);
  const [schedName, setSchedName] = useState('Daily Executive Summary');
  const [schedType, setSchedType] = useState('DAILY_COLLECTIONS');
  const [schedFreq, setSchedFreq] = useState('DAILY');
  const [schedFormat, setSchedFormat] = useState('PDF');
  const [schedRecipients, setSchedRecipients] = useState('');
  const [isSavingSchedule, setIsSavingSchedule] = useState(false);

  // Preview modal
  const [previewData, setPreviewData] = useState<ReportPreviewData | null>(null);

  const reports: ReportCard[] = [
    {
      key: 'DAILY_COLLECTIONS',
      title: 'Daily collections',
      description: 'Settled payments received by day and channel (M-PESA & Bank).',
      defaultFormat: 'PDF',
    },
    {
      key: 'WEEKLY_SUMMARY',
      title: 'Weekly summary',
      description: '7-day cross-channel collections rollup and payer breakdown.',
      defaultFormat: 'PDF',
    },
    {
      key: 'MONTHLY_STATEMENT',
      title: 'Monthly statement',
      description: 'Month-to-date cash receipts and operational statement.',
      defaultFormat: 'PDF',
    },
    {
      key: 'RECONCILIATION_REPORT',
      title: 'Reconciliation report',
      description: 'Matched, partial and unresolved exception items.',
      defaultFormat: 'PDF',
    },
    {
      key: 'AGED_RECEIVABLES',
      title: 'Aged receivables',
      description: 'Who owes what, and for how long across overdue buckets.',
      defaultFormat: 'CSV',
    },
    {
      key: 'VAT_SUMMARY',
      title: 'VAT summary',
      description: 'Output VAT (16%) and eTIMS compliance status for your accountant.',
      defaultFormat: 'CSV',
    },
    {
      key: 'TRIAL_BALANCE',
      title: 'Trial balance',
      description: 'Balanced general ledger accounts at a chosen date.',
      defaultFormat: 'PDF',
    },
  ];

  const showToast = (msg: string) => {
    setToastMessage(msg);
    setTimeout(() => setToastMessage(null), 4000);
  };

  const loadReportsData = async () => {
    const [sumRes, schedRes, histRes] = await Promise.allSettled([
      apiRequest<DailySummaryData>('/reports/daily-summary'),
      apiRequest<ReportScheduleItem[]>('/reports/schedules'),
      apiRequest<GeneratedReportItem[]>('/reports/history?limit=15'),
    ]);
    if (sumRes.status === 'fulfilled') setDailySummary(sumRes.value);
    if (schedRes.status === 'fulfilled') setSchedules(schedRes.value || []);
    if (histRes.status === 'fulfilled') setHistory(histRes.value || []);
  };

  useEffect(() => {
    loadReportsData();
  }, []);

  const buildQueryParams = (reportType: string, format?: string) => {
    const params = new URLSearchParams({ report_type: reportType });
    if (format) params.set('export_format', format);
    if (startDate) params.set('start_date', startDate);
    if (endDate) params.set('end_date', endDate);
    return params.toString();
  };

  const handleDownload = async (report: ReportCard, format: 'PDF' | 'CSV') => {
    try {
      setDownloadingKey(`${report.key}:${format}`);
      await apiDownload(
        `/reports/export?${buildQueryParams(report.key, format)}`,
        `${report.key.toLowerCase()}.${format.toLowerCase()}`
      );
      showToast(`Downloaded ${report.title} (${format}).`);
      loadReportsData();
    } catch (err: any) {
      showToast(err.message || 'Export failed.');
    } finally {
      setDownloadingKey(null);
    }
  };

  const handlePreview = async (report: ReportCard) => {
    try {
      const data = await apiRequest<ReportPreviewData>(
        `/reports/preview?${buildQueryParams(report.key)}`
      );
      setPreviewData(data);
    } catch (err: any) {
      showToast(err.message || 'Could not load report preview.');
    }
  };

  const handleCreateSchedule = async (e: React.FormEvent) => {
    e.preventDefault();
    try {
      setIsSavingSchedule(true);
      const emails = schedRecipients
        .split(',')
        .map((s) => s.trim())
        .filter(Boolean);
      await apiRequest('/reports/schedules', {
        method: 'POST',
        body: JSON.stringify({
          name: schedName,
          report_type: schedType,
          frequency: schedFreq,
          export_format: schedFormat,
          recipients: emails,
          is_active: true,
        }),
      });
      setIsScheduleModalOpen(false);
      setSchedRecipients('');
      await loadReportsData();
      showToast('Scheduled report created.');
    } catch (err: any) {
      showToast(err.message || 'Failed to save schedule.');
    } finally {
      setIsSavingSchedule(false);
    }
  };

  const handleSendScheduleNow = async (scheduleId: string) => {
    try {
      await apiRequest(`/reports/schedules/${scheduleId}/send-now`, { method: 'POST' });
      await loadReportsData();
      showToast('Scheduled report generated and queued for delivery.');
    } catch (err: any) {
      showToast(err.message || 'Dispatch failed.');
    }
  };

  const handleToggleSchedule = async (sched: ReportScheduleItem) => {
    try {
      await apiRequest(`/reports/schedules/${sched.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ is_active: !sched.is_active }),
      });
      await loadReportsData();
    } catch (err: any) {
      showToast(err.message || 'Failed to update schedule.');
    }
  };

  const handleDeleteSchedule = async (scheduleId: string) => {
    try {
      await apiRequest(`/reports/schedules/${scheduleId}`, { method: 'DELETE' });
      await loadReportsData();
      showToast('Schedule removed.');
    } catch (err: any) {
      showToast(err.message || 'Could not delete schedule.');
    }
  };

  return (
    <div className="space-y-8 max-w-7xl mx-auto font-sans">
      {toastMessage && (
        <div className="fixed top-5 right-5 z-50 flex items-center space-x-2 bg-emerald-600 text-white px-4 py-3 rounded-2xl shadow-xl text-xs font-semibold animate-in fade-in">
          <CheckCircle2 className="w-4 h-4" />
          <span>{toastMessage}</span>
        </div>
      )}

      {/* Header + Date Range Filter */}
      <div className="flex flex-col md:flex-row md:items-end justify-between gap-4">
        <div>
          <h1 className="text-3xl font-extrabold text-slate-950 tracking-tight">Reports</h1>
          <p className="text-xs text-slate-500 mt-1">
            Live database exports (PDF &amp; CSV) and automated recurring report schedules.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-3 text-xs">
          <div className="flex items-center space-x-2 bg-white border border-slate-200 rounded-xl px-3 py-2">
            <Calendar className="w-3.5 h-3.5 text-slate-400" />
            <input
              type="date"
              value={startDate}
              onChange={(e) => setStartDate(e.target.value)}
              className="outline-none text-slate-700 font-mono"
            />
            <span className="text-slate-400">to</span>
            <input
              type="date"
              value={endDate}
              onChange={(e) => setEndDate(e.target.value)}
              className="outline-none text-slate-700 font-mono"
            />
            {(startDate || endDate) && (
              <button
                type="button"
                onClick={() => {
                  setStartDate('');
                  setEndDate('');
                }}
                className="text-slate-400 hover:text-slate-800"
              >
                Clear
              </button>
            )}
          </div>

          <button
            type="button"
            onClick={() => setIsScheduleModalOpen(true)}
            className="px-4 py-2.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white font-bold flex items-center space-x-1.5 shadow-sm"
          >
            <Plus className="w-3.5 h-3.5" />
            <span>Schedule Report</span>
          </button>
        </div>
      </div>

      {/* Live Daily Executive Summary Strip */}
      {dailySummary && (
        <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-4">
          <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
            <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
              Collections Today ({dailySummary.date})
            </div>
            <div className="text-2xl font-extrabold text-slate-950 mt-1">
              {dailySummary.collections_today}
            </div>
            <div className="text-[11px] text-slate-500 mt-1">
              {dailySummary.transaction_count ?? 0} settled receipts
            </div>
          </div>

          <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
            <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
              M-PESA vs Bank Split
            </div>
            <div className="text-sm font-bold text-slate-900 mt-2">
              M-PESA: {dailySummary.mpesa_total}
            </div>
            <div className="text-xs text-slate-600 mt-0.5">
              Bank: {dailySummary.bank_total}
            </div>
          </div>

          <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
            <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
              Reconciliation Status
            </div>
            <div className="text-2xl font-extrabold text-emerald-600 mt-1">
              {dailySummary.reconciled_percentage}
            </div>
            <div className="text-[11px] text-slate-500 mt-1">
              {dailySummary.unmatched_exceptions} open exceptions
            </div>
          </div>

          <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
            <div className="text-[11px] font-semibold uppercase tracking-wider text-slate-400">
              eTIMS Compliance
            </div>
            <div className="text-xs font-semibold text-slate-800 mt-2 leading-relaxed">
              {dailySummary.etims_status}
            </div>
          </div>
        </div>
      )}

      {/* Report Export Cards Grid */}
      <div className="grid grid-cols-1 sm:grid-cols-2 lg:grid-cols-4 gap-6 items-stretch">
        {reports.map((r) => (
          <div
            key={r.key}
            className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm flex flex-col justify-between space-y-5 hover:border-slate-300 transition min-h-[210px]"
          >
            <div>
              <div className="flex items-start justify-between gap-2">
                <h2 className="text-lg font-bold text-slate-950">{r.title}</h2>
                <button
                  type="button"
                  onClick={() => handlePreview(r)}
                  title="Preview table"
                  className="p-1.5 rounded-lg text-slate-400 hover:text-slate-900 hover:bg-slate-100"
                >
                  <Eye className="w-4 h-4" />
                </button>
              </div>
              <p className="text-xs text-slate-500 mt-2 leading-relaxed">{r.description}</p>
            </div>

            <div className="grid grid-cols-2 gap-2">
              <button
                type="button"
                disabled={downloadingKey === `${r.key}:PDF`}
                onClick={() => handleDownload(r, 'PDF')}
                className={`py-2.5 px-3 rounded-xl font-bold text-xs transition flex items-center justify-center space-x-1.5 ${
                  r.defaultFormat === 'PDF'
                    ? 'bg-[#080D18] hover:bg-slate-900 text-white shadow-sm'
                    : 'bg-slate-100 hover:bg-slate-200 text-slate-800'
                }`}
              >
                <Download className="w-3.5 h-3.5" />
                <span>{downloadingKey === `${r.key}:PDF` ? '...' : 'PDF'}</span>
              </button>
              <button
                type="button"
                disabled={downloadingKey === `${r.key}:CSV`}
                onClick={() => handleDownload(r, 'CSV')}
                className={`py-2.5 px-3 rounded-xl font-bold text-xs transition flex items-center justify-center space-x-1.5 ${
                  r.defaultFormat === 'CSV'
                    ? 'bg-[#080D18] hover:bg-slate-900 text-white shadow-sm'
                    : 'bg-slate-100 hover:bg-slate-200 text-slate-800'
                }`}
              >
                <Download className="w-3.5 h-3.5" />
                <span>{downloadingKey === `${r.key}:CSV` ? '...' : 'CSV'}</span>
              </button>
            </div>
          </div>
        ))}
      </div>

      {/* Scheduled Report Distribution */}
      <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-4">
        <div className="flex items-center justify-between">
          <div>
            <h2 className="text-lg font-bold text-slate-950 flex items-center space-x-2">
              <Mail className="w-4 h-4 text-[#16A6D9]" />
              <span>Scheduled Report Distributions</span>
            </h2>
            <p className="text-xs text-slate-500 mt-0.5">
              Automated daily, weekly, and monthly exports emailed directly via SMTP.
            </p>
          </div>
          <button
            type="button"
            onClick={loadReportsData}
            className="p-2 rounded-xl border border-slate-200 text-slate-600 hover:text-slate-900"
          >
            <RefreshCw className="w-3.5 h-3.5" />
          </button>
        </div>

        <div className="overflow-x-auto text-xs">
          <table className="w-full text-left">
            <thead>
              <tr className="border-b border-slate-100 text-slate-400">
                <th className="pb-3 font-normal">Schedule Name</th>
                <th className="pb-3 font-normal">Report / Format</th>
                <th className="pb-3 font-normal">Cadence</th>
                <th className="pb-3 font-normal">Recipients</th>
                <th className="pb-3 font-normal">Last Sent</th>
                <th className="pb-3 font-normal">Status</th>
                <th className="pb-3 font-normal text-right">Actions</th>
              </tr>
            </thead>
            <tbody className="divide-y divide-slate-100 text-slate-700">
              {schedules.length === 0 ? (
                <tr>
                  <td colSpan={7} className="py-8 text-center text-slate-400">
                    No recurring report schedules configured yet. Click "Schedule Report" above to automate delivery.
                  </td>
                </tr>
              ) : (
                schedules.map((s) => (
                  <tr key={s.id} className="hover:bg-slate-50/70">
                    <td className="py-3 font-semibold text-slate-900">{s.name}</td>
                    <td className="py-3 font-mono">
                      {s.report_type} ({s.export_format})
                    </td>
                    <td className="py-3">{s.frequency}</td>
                    <td className="py-3 text-slate-500">
                      {s.recipients.length > 0 ? s.recipients.join(', ') : 'Workspace Owner Email'}
                    </td>
                    <td className="py-3 font-mono text-slate-500">
                      {s.last_sent_at ? new Date(s.last_sent_at).toLocaleString('en-KE') : 'Pending first run'}
                    </td>
                    <td className="py-3">
                      <button
                        type="button"
                        onClick={() => handleToggleSchedule(s)}
                        className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold ${
                          s.is_active ? 'bg-emerald-100 text-emerald-800' : 'bg-slate-100 text-slate-500'
                        }`}
                      >
                        {s.is_active ? 'ACTIVE' : 'PAUSED'}
                      </button>
                    </td>
                    <td className="py-3 text-right space-x-2">
                      <button
                        type="button"
                        onClick={() => handleSendScheduleNow(s.id)}
                        className="px-2.5 py-1 rounded-lg bg-[#080D18] text-white font-semibold inline-flex items-center space-x-1"
                      >
                        <Send className="w-3 h-3" />
                        <span>Send Now</span>
                      </button>
                      <button
                        type="button"
                        onClick={() => handleDeleteSchedule(s.id)}
                        className="p-1.5 rounded-lg text-rose-600 hover:bg-rose-50 inline-flex items-center"
                      >
                        <Trash2 className="w-3.5 h-3.5" />
                      </button>
                    </td>
                  </tr>
                ))
              )}
            </tbody>
          </table>
        </div>
      </div>

      {/* Recent Export Audit Log */}
      {history.length > 0 && (
        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-4">
          <h2 className="text-base font-bold text-slate-950 flex items-center space-x-2">
            <FileText className="w-4 h-4 text-slate-500" />
            <span>Recent Generated Exports</span>
          </h2>
          <div className="overflow-x-auto text-xs">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-slate-100 text-slate-400">
                  <th className="pb-2 font-normal">Report</th>
                  <th className="pb-2 font-normal">Period</th>
                  <th className="pb-2 font-normal">Rows</th>
                  <th className="pb-2 font-normal">Status</th>
                  <th className="pb-2 font-normal">Generated</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 text-slate-700">
                {history.map((h) => (
                  <tr key={h.id}>
                    <td className="py-2.5 font-mono font-semibold text-slate-900">
                      {h.report_type} ({h.export_format})
                    </td>
                    <td className="py-2.5 font-mono text-slate-500">
                      {h.period_start || '—'} → {h.period_end || '—'}
                    </td>
                    <td className="py-2.5">{h.row_count}</td>
                    <td className="py-2.5">
                      <span className="px-2 py-0.5 rounded-full bg-slate-100 text-slate-700 font-semibold text-[10px]">
                        {h.status}
                      </span>
                    </td>
                    <td className="py-2.5 text-slate-500 font-mono">
                      {new Date(h.created_at).toLocaleString('en-KE')}
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Create Schedule Modal */}
      {isScheduleModalOpen && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm">
          <div className="w-full max-w-md bg-white rounded-3xl shadow-2xl p-6 space-y-4">
            <div className="flex items-center justify-between pb-3 border-b border-slate-100">
              <h3 className="text-base font-extrabold text-slate-950">New Scheduled Report</h3>
              <button
                type="button"
                onClick={() => setIsScheduleModalOpen(false)}
                className="p-1 text-slate-400 hover:text-slate-900"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <form onSubmit={handleCreateSchedule} className="space-y-3 text-xs">
              <div>
                <label className="block font-semibold text-slate-700 mb-1">Schedule Name</label>
                <input
                  type="text"
                  required
                  value={schedName}
                  onChange={(e) => setSchedName(e.target.value)}
                  className="w-full px-3 py-2 rounded-xl border border-slate-300"
                />
              </div>
              <div className="grid grid-cols-2 gap-3">
                <div>
                  <label className="block font-semibold text-slate-700 mb-1">Report Type</label>
                  <select
                    value={schedType}
                    onChange={(e) => setSchedType(e.target.value)}
                    className="w-full px-3 py-2 rounded-xl border border-slate-300 bg-white"
                  >
                    {reports.map((r) => (
                      <option key={r.key} value={r.key}>
                        {r.title}
                      </option>
                    ))}
                  </select>
                </div>
                <div>
                  <label className="block font-semibold text-slate-700 mb-1">Frequency</label>
                  <select
                    value={schedFreq}
                    onChange={(e) => setSchedFreq(e.target.value)}
                    className="w-full px-3 py-2 rounded-xl border border-slate-300 bg-white"
                  >
                    <option value="DAILY">Daily</option>
                    <option value="WEEKLY">Weekly</option>
                    <option value="MONTHLY">Monthly</option>
                  </select>
                </div>
              </div>
              <div>
                <label className="block font-semibold text-slate-700 mb-1">Format</label>
                <select
                  value={schedFormat}
                  onChange={(e) => setSchedFormat(e.target.value)}
                  className="w-full px-3 py-2 rounded-xl border border-slate-300 bg-white"
                >
                  <option value="PDF">PDF Statement</option>
                  <option value="CSV">CSV Spreadsheet</option>
                </select>
              </div>
              <div>
                <label className="block font-semibold text-slate-700 mb-1">
                  Recipient Emails (comma-separated, blank for Workspace Email)
                </label>
                <input
                  type="text"
                  value={schedRecipients}
                  onChange={(e) => setSchedRecipients(e.target.value)}
                  placeholder="finance@company.co.ke, cfo@company.co.ke"
                  className="w-full px-3 py-2 rounded-xl border border-slate-300"
                />
              </div>
              <div className="flex justify-end space-x-2 pt-2">
                <button
                  type="button"
                  onClick={() => setIsScheduleModalOpen(false)}
                  className="px-4 py-2 rounded-xl border border-slate-200 font-semibold"
                >
                  Cancel
                </button>
                <button
                  type="submit"
                  disabled={isSavingSchedule}
                  className="px-5 py-2 rounded-xl bg-[#080D18] text-white font-bold"
                >
                  {isSavingSchedule ? 'Saving...' : 'Create Schedule'}
                </button>
              </div>
            </form>
          </div>
        </div>
      )}

      {/* Preview Modal */}
      {previewData && (
        <div className="fixed inset-0 z-50 flex items-center justify-center p-4 bg-black/60 backdrop-blur-sm">
          <div className="w-full max-w-4xl bg-white rounded-3xl shadow-2xl p-6 space-y-4 max-h-[85vh] flex flex-col">
            <div className="flex items-center justify-between pb-3 border-b border-slate-100">
              <div>
                <h3 className="text-base font-extrabold text-slate-950">{previewData.title}</h3>
                <p className="text-xs text-slate-500">
                  {previewData.period_start} to {previewData.period_end}
                </p>
              </div>
              <button
                type="button"
                onClick={() => setPreviewData(null)}
                className="p-1.5 rounded-lg text-slate-400 hover:text-slate-900"
              >
                <X className="w-4 h-4" />
              </button>
            </div>
            <div className="grid grid-cols-2 sm:grid-cols-4 gap-3 text-xs">
              {Object.entries(previewData.summary).map(([k, v]) => (
                <div key={k} className="bg-slate-50 border border-slate-100 rounded-xl p-3">
                  <div className="text-[10px] text-slate-400 uppercase font-semibold">{k}</div>
                  <div className="font-bold text-slate-900 mt-0.5">{v}</div>
                </div>
              ))}
            </div>
            <div className="overflow-auto flex-1 text-xs">
              <table className="w-full text-left">
                <thead>
                  <tr className="border-b border-slate-200 text-slate-400">
                    {previewData.headers.map((h) => (
                      <th key={h} className="pb-2 pr-4 font-semibold">
                        {h}
                      </th>
                    ))}
                  </tr>
                </thead>
                <tbody className="divide-y divide-slate-100">
                  {previewData.rows.length === 0 ? (
                    <tr>
                      <td colSpan={previewData.headers.length} className="py-8 text-center text-slate-400">
                        No rows for this date range.
                      </td>
                    </tr>
                  ) : (
                    previewData.rows.map((row, idx) => (
                      <tr key={idx}>
                        {row.map((cell, cidx) => (
                          <td key={cidx} className="py-2 pr-4 font-mono text-slate-700">
                            {cell}
                          </td>
                        ))}
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
