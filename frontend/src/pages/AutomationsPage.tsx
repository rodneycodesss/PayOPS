import React, { useEffect, useState } from 'react';
import {
  Activity,
  AlertTriangle,
  CheckCircle2,
  Clock,
  Eye,
  Loader2,
  Pause,
  Play,
  RefreshCw,
  RotateCcw,
  Settings2,
  ShieldAlert,
  X,
} from 'lucide-react';
import { apiRequest } from '../services/api';

interface QueueSummary {
  queued: number;
  running: number;
  succeeded: number;
  failed: number;
  dead: number;
  total_jobs: number;
  active_schedules: number;
  enabled_rules: number;
  last_run_at: string | null;
  last_run_status: string | null;
}

interface JobRecord {
  id: string;
  tenant_id: string | null;
  job_type: string;
  payload: Record<string, any>;
  status: 'QUEUED' | 'RUNNING' | 'SUCCEEDED' | 'FAILED' | 'DEAD';
  priority: number;
  idempotency_key: string | null;
  attempts: number;
  max_attempts: number;
  backoff_seconds: number;
  run_at: string;
  locked_until: string | null;
  locked_by: string | null;
  started_at: string | null;
  completed_at: string | null;
  last_error: string | null;
  last_result: Record<string, any> | null;
  created_at: string;
}

interface JobRunRecord {
  id: string;
  attempt_number: number;
  worker_id: string;
  trigger_source: string;
  status: string;
  started_at: string;
  finished_at: string | null;
  duration_ms: number | null;
  result_summary: Record<string, any> | null;
  error_message: string | null;
  error_traceback: string | null;
}

interface JobDetail extends JobRecord {
  runs: JobRunRecord[];
}

interface ScheduledTaskRecord {
  id: string;
  task_key: string;
  name: string;
  description: string | null;
  job_type: string;
  cron_expression: string;
  timezone: string;
  payload: Record<string, any>;
  is_active: boolean;
  last_run_at: string | null;
  next_run_at: string;
  last_job_id: string | null;
}

interface AutomationRuleRecord {
  id: string;
  rule_key: string;
  name: string;
  description: string | null;
  job_type: string;
  is_enabled: boolean;
  config_json: Record<string, any>;
  updated_at: string;
}

interface HandlerSpec {
  job_type: string;
  description: string;
  tenant_scoped: boolean;
}

interface HealthAlertItem {
  id: string;
  event_type: string;
  subject: string;
  message: string;
  metadata: Record<string, any>;
  status: string;
  created_at: string;
}

interface HealthAlertsData {
  status: 'healthy' | 'degraded';
  checked_at: string;
  database: { connected: boolean; latency_ms: number };
  queue: { queued: number; failed_retrying: number; dead_letter: number };
  webhooks_24h: {
    inbound_total: number;
    inbound_errors: number;
    outbound_total: number;
    outbound_delivered: number;
    outbound_failures: number;
  };
  open_reconciliation_exceptions: number;
  alerts: HealthAlertItem[];
}

const STATUS_BADGES: Record<string, string> = {
  QUEUED: 'bg-sky-100 text-sky-800',
  RUNNING: 'bg-indigo-100 text-indigo-800',
  SUCCEEDED: 'bg-emerald-100 text-emerald-800',
  FAILED: 'bg-amber-100 text-amber-800',
  DEAD: 'bg-rose-100 text-rose-800',
};

const formatDateTime = (iso?: string | null) => {
  if (!iso) return '—';
  try {
    return new Date(iso).toLocaleString('en-KE', {
      month: 'short',
      day: '2-digit',
      hour: '2-digit',
      minute: '2-digit',
      second: '2-digit',
    });
  } catch {
    return iso;
  }
};

export const AutomationsPage: React.FC = () => {
  const [activeTab, setActiveTab] = useState<'jobs' | 'schedules' | 'rules' | 'alerts'>('jobs');
  const [statusFilter, setStatusFilter] = useState<string>('ALL');

  const [summary, setSummary] = useState<QueueSummary | null>(null);
  const [jobs, setJobs] = useState<JobRecord[]>([]);
  const [schedules, setSchedules] = useState<ScheduledTaskRecord[]>([]);
  const [rules, setRules] = useState<AutomationRuleRecord[]>([]);
  const [handlers, setHandlers] = useState<HandlerSpec[]>([]);
  const [healthAlerts, setHealthAlerts] = useState<HealthAlertsData | null>(null);
  const [isScanningAnomalies, setIsScanningAnomalies] = useState(false);

  const [selectedJob, setSelectedJob] = useState<JobDetail | null>(null);
  const [isLoading, setIsLoading] = useState<boolean>(true);
  const [actionBusyId, setActionBusyId] = useState<string | null>(null);
  const [selectedEnqueueType, setSelectedEnqueueType] = useState<string>('reconciliation.run');
  const [toast, setToast] = useState<{ type: 'success' | 'error'; message: string } | null>(null);

  const showToast = (type: 'success' | 'error', message: string) => {
    setToast({ type, message });
    setTimeout(() => setToast(null), 4500);
  };

  const loadAutomationData = async (filterStatus = statusFilter) => {
    setIsLoading(true);
    try {
      const query = filterStatus === 'ALL' ? '' : `?status_filter=${encodeURIComponent(filterStatus)}`;
      const [sumRes, jobsRes, schedRes, rulesRes, handlersRes, alertsRes] = await Promise.all([
        apiRequest<QueueSummary>('/automations/summary'),
        apiRequest<JobRecord[]>(`/automations/native-jobs${query}`),
        apiRequest<ScheduledTaskRecord[]>('/automations/schedules'),
        apiRequest<AutomationRuleRecord[]>('/automations/rules'),
        apiRequest<HandlerSpec[]>('/automations/handlers'),
        apiRequest<HealthAlertsData>('/automations/health-alerts').catch(() => null),
      ]);
      setSummary(sumRes);
      setJobs(jobsRes);
      setSchedules(schedRes);
      setRules(rulesRes);
      setHandlers(handlersRes.filter((h) => h.tenant_scoped));
      if (alertsRes) setHealthAlerts(alertsRes);
    } catch (err: any) {
      showToast('error', err.message || 'Failed to load automation queue data.');
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    loadAutomationData(statusFilter);
  }, [statusFilter]);

  const handleEnqueueNow = async () => {
    setActionBusyId('enqueue-now');
    try {
      const res = await apiRequest<{ job: JobRecord }>('/automations/native-jobs', {
        method: 'POST',
        body: JSON.stringify({
          job_type: selectedEnqueueType,
          payload: {},
          run_now: true,
        }),
      });
      showToast('success', `Executed ${res.job.job_type} (${res.job.status}).`);
      await loadAutomationData();
    } catch (err: any) {
      showToast('error', err.message || 'Failed to enqueue job.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleRetryJob = async (jobId: string, runNow = true) => {
    setActionBusyId(jobId);
    try {
      const res = await apiRequest<{ job: JobRecord }>(`/automations/native-jobs/${jobId}/retry`, {
        method: 'POST',
        body: JSON.stringify({ run_now: runNow }),
      });
      showToast('success', `Job ${res.job.job_type} retried (status: ${res.job.status}).`);
      await loadAutomationData();
      if (selectedJob && selectedJob.id === jobId) {
        const detail = await apiRequest<JobDetail>(`/automations/native-jobs/${jobId}`);
        setSelectedJob(detail);
      }
    } catch (err: any) {
      showToast('error', err.message || 'Retry failed.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleInspectJob = async (jobId: string) => {
    setActionBusyId(`inspect-${jobId}`);
    try {
      const detail = await apiRequest<JobDetail>(`/automations/native-jobs/${jobId}`);
      setSelectedJob(detail);
    } catch (err: any) {
      showToast('error', err.message || 'Could not load job execution history.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleToggleSchedule = async (task: ScheduledTaskRecord) => {
    setActionBusyId(task.id);
    try {
      await apiRequest(`/automations/schedules/${task.id}`, {
        method: 'PATCH',
        body: JSON.stringify({ is_active: !task.is_active }),
      });
      showToast('success', `${task.name} ${!task.is_active ? 'resumed' : 'paused'}.`);
      await loadAutomationData();
    } catch (err: any) {
      showToast('error', err.message || 'Failed to update schedule.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleTriggerSchedule = async (task: ScheduledTaskRecord) => {
    setActionBusyId(`trig-${task.id}`);
    try {
      await apiRequest(`/automations/schedules/${task.id}/trigger`, {
        method: 'POST',
      });
      showToast('success', `Triggered ${task.name}.`);
      await loadAutomationData();
    } catch (err: any) {
      showToast('error', err.message || 'Failed to trigger schedule.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleToggleRule = async (rule: AutomationRuleRecord) => {
    setActionBusyId(rule.id);
    try {
      await apiRequest(`/automations/rules/${rule.rule_key}`, {
        method: 'PATCH',
        body: JSON.stringify({ is_enabled: !rule.is_enabled }),
      });
      showToast('success', `${rule.name} ${!rule.is_enabled ? 'enabled' : 'disabled'}.`);
      await loadAutomationData();
    } catch (err: any) {
      showToast('error', err.message || 'Failed to update rule.');
    } finally {
      setActionBusyId(null);
    }
  };

  const handleRunAnomalyScan = async () => {
    setIsScanningAnomalies(true);
    try {
      const res = await apiRequest<{ signals_detected: number; alerts_emitted: number }>(
        '/automations/health-alerts/scan',
        { method: 'POST' }
      );
      showToast(
        'success',
        `Anomaly scan complete (${res.signals_detected} signals detected, ${res.alerts_emitted} new alerts).`
      );
      await loadAutomationData();
    } catch (err: any) {
      showToast('error', err.message || 'Anomaly scan failed.');
    } finally {
      setIsScanningAnomalies(false);
    }
  };

  return (
    <div className="space-y-6 max-w-7xl mx-auto font-sans">
      {toast && (
        <div
          className={`fixed top-5 right-5 z-50 flex items-center space-x-2 px-4 py-3 rounded-2xl shadow-xl text-xs font-semibold ${
            toast.type === 'success' ? 'bg-emerald-600 text-white' : 'bg-rose-600 text-white'
          }`}
        >
          {toast.type === 'success' ? (
            <CheckCircle2 className="w-4 h-4 shrink-0" />
          ) : (
            <AlertTriangle className="w-4 h-4 shrink-0" />
          )}
          <span>{toast.message}</span>
        </div>
      )}

      {/* Header */}
      <div className="flex flex-col sm:flex-row sm:items-center sm:justify-between gap-4">
        <div>
          <h1 className="text-3xl font-extrabold text-slate-950 tracking-tight">
            Native Automation Engine
          </h1>
          <p className="text-sm text-slate-500 mt-1">
            PostgreSQL-backed background job queue, schedules, and retry controls with zero third-party workflow tools.
          </p>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <select
            value={selectedEnqueueType}
            onChange={(e) => setSelectedEnqueueType(e.target.value)}
            className="px-3 py-2 rounded-xl border border-slate-200 bg-white text-xs font-semibold text-slate-800 focus:outline-none focus:border-[#16A6D9]"
          >
            {(handlers.length > 0
              ? handlers
              : [
                  { job_type: 'reconciliation.run', description: 'Run Reconciliation', tenant_scoped: true },
                  { job_type: 'reconciliation.exception_digest', description: 'Exception Digest', tenant_scoped: true },
                ]
            ).map((h) => (
              <option key={h.job_type} value={h.job_type}>
                {h.job_type}
              </option>
            ))}
          </select>

          <button
            type="button"
            onClick={handleEnqueueNow}
            disabled={actionBusyId === 'enqueue-now'}
            className="px-4 py-2 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold flex items-center space-x-2 transition shadow-sm disabled:opacity-50"
          >
            {actionBusyId === 'enqueue-now' ? (
              <Loader2 className="w-3.5 h-3.5 animate-spin" />
            ) : (
              <Play className="w-3.5 h-3.5 text-[#16A6D9]" />
            )}
            <span>Run Job Now</span>
          </button>

          <button
            type="button"
            onClick={() => loadAutomationData()}
            disabled={isLoading}
            className="px-3.5 py-2 rounded-xl bg-white hover:bg-slate-50 border border-slate-200 text-slate-700 text-xs font-semibold flex items-center space-x-1.5 transition"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
            <span>Refresh</span>
          </button>
        </div>
      </div>

      {/* Queue Health Observability Strip */}
      <div className="grid grid-cols-2 sm:grid-cols-5 gap-4">
        <div className="bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Queued</div>
          <div className="text-3xl font-extrabold text-sky-600 mt-2">{summary?.queued ?? 0}</div>
        </div>
        <div className="bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Running</div>
          <div className="text-3xl font-extrabold text-indigo-600 mt-2">{summary?.running ?? 0}</div>
        </div>
        <div className="bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Succeeded</div>
          <div className="text-3xl font-extrabold text-emerald-600 mt-2">{summary?.succeeded ?? 0}</div>
        </div>
        <div className="bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Failed (Retrying)</div>
          <div className="text-3xl font-extrabold text-amber-600 mt-2">{summary?.failed ?? 0}</div>
        </div>
        <div className="bg-white border border-slate-200/80 rounded-3xl p-5 shadow-sm">
          <div className="text-xs font-semibold text-slate-400 uppercase tracking-wider">Dead-Letter</div>
          <div className="text-3xl font-extrabold text-rose-600 mt-2">{summary?.dead ?? 0}</div>
        </div>
      </div>

      {/* Sub-navigation Tabs */}
      <div className="flex items-center space-x-2 border-b border-slate-200 pb-1">
        <button
          type="button"
          onClick={() => setActiveTab('jobs')}
          className={`px-4 py-2 text-xs font-bold rounded-t-xl transition flex items-center space-x-2 ${
            activeTab === 'jobs'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:text-slate-950'
          }`}
        >
          <Activity className="w-3.5 h-3.5" />
          <span>Job Queue ({jobs.length})</span>
        </button>

        <button
          type="button"
          onClick={() => setActiveTab('schedules')}
          className={`px-4 py-2 text-xs font-bold rounded-t-xl transition flex items-center space-x-2 ${
            activeTab === 'schedules'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:text-slate-950'
          }`}
        >
          <Clock className="w-3.5 h-3.5" />
          <span>Scheduled Tasks ({schedules.length})</span>
        </button>

        <button
          type="button"
          onClick={() => setActiveTab('rules')}
          className={`px-4 py-2 text-xs font-bold rounded-t-xl transition flex items-center space-x-2 ${
            activeTab === 'rules'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:text-slate-950'
          }`}
        >
          <Settings2 className="w-3.5 h-3.5" />
          <span>Automation Rules ({rules.length})</span>
        </button>

        <button
          type="button"
          onClick={() => setActiveTab('alerts')}
          className={`px-4 py-2 text-xs font-bold rounded-t-xl transition flex items-center space-x-2 ${
            activeTab === 'alerts'
              ? 'bg-[#080D18] text-white'
              : 'text-slate-600 hover:text-slate-950'
          }`}
        >
          <ShieldAlert className="w-3.5 h-3.5" />
          <span>Health &amp; Alerts ({healthAlerts?.alerts.length ?? 0})</span>
        </button>
      </div>

      {/* Tab Content */}
      {activeTab === 'jobs' && (
        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-5">
          {/* Status Filter Strip */}
          <div className="flex flex-wrap items-center gap-2">
            {['ALL', 'QUEUED', 'RUNNING', 'FAILED', 'DEAD', 'SUCCEEDED'].map((st) => (
              <button
                key={st}
                type="button"
                onClick={() => setStatusFilter(st)}
                className={`px-3 py-1.5 rounded-full text-xs font-semibold transition ${
                  statusFilter === st
                    ? 'bg-[#16A6D9] text-slate-950'
                    : 'bg-slate-100 text-slate-600 hover:bg-slate-200'
                }`}
              >
                {st}
              </button>
            ))}
          </div>

          <div className="overflow-x-auto text-sm">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-slate-100 text-xs text-slate-400 font-medium">
                  <th className="pb-4 font-normal">Job Type</th>
                  <th className="pb-4 font-normal">Status</th>
                  <th className="pb-4 font-normal">Attempts</th>
                  <th className="pb-4 font-normal">Scheduled / Run At</th>
                  <th className="pb-4 font-normal">Last Error</th>
                  <th className="pb-4 font-normal text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 text-slate-800">
                {jobs.length === 0 ? (
                  <tr>
                    <td colSpan={6} className="py-12 text-center text-xs text-slate-400">
                      No background jobs recorded yet for this filter. Use "Run Job Now" or wait for the scheduled tick.
                    </td>
                  </tr>
                ) : (
                  jobs.map((job) => (
                    <tr key={job.id} className="hover:bg-slate-50/60 transition">
                      <td className="py-4 font-mono font-bold text-xs text-slate-900">
                        <div>{job.job_type}</div>
                        <div className="text-[10px] font-normal text-slate-400 mt-0.5">
                          {job.id.slice(0, 8)}
                        </div>
                      </td>
                      <td className="py-4">
                        <span
                          className={`inline-block px-3 py-1 rounded-full text-xs font-semibold ${
                            STATUS_BADGES[job.status] || 'bg-slate-100 text-slate-700'
                          }`}
                        >
                          {job.status}
                        </span>
                      </td>
                      <td className="py-4 font-mono text-xs text-slate-600">
                        {job.attempts} / {job.max_attempts}
                      </td>
                      <td className="py-4 text-xs text-slate-600 font-mono">
                        {formatDateTime(job.run_at)}
                      </td>
                      <td className="py-4 text-xs text-rose-600 max-w-xs truncate">
                        {job.last_error || <span className="text-slate-400">—</span>}
                      </td>
                      <td className="py-4 text-right space-x-2 whitespace-nowrap">
                        <button
                          type="button"
                          onClick={() => handleInspectJob(job.id)}
                          disabled={actionBusyId === `inspect-${job.id}`}
                          className="inline-flex items-center space-x-1 px-3 py-1.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs font-semibold transition"
                        >
                          <Eye className="w-3.5 h-3.5" />
                          <span>Runs</span>
                        </button>

                        {(job.status === 'FAILED' || job.status === 'DEAD') && (
                          <button
                            type="button"
                            onClick={() => handleRetryJob(job.id, true)}
                            disabled={actionBusyId === job.id}
                            className="inline-flex items-center space-x-1 px-3 py-1.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold transition disabled:opacity-50"
                          >
                            {actionBusyId === job.id ? (
                              <Loader2 className="w-3.5 h-3.5 animate-spin" />
                            ) : (
                              <RotateCcw className="w-3.5 h-3.5 text-[#16A6D9]" />
                            )}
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
      )}

      {activeTab === 'schedules' && (
        <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm">
          <div className="overflow-x-auto text-sm">
            <table className="w-full text-left">
              <thead>
                <tr className="border-b border-slate-100 text-xs text-slate-400 font-medium">
                  <th className="pb-4 font-normal">Schedule</th>
                  <th className="pb-4 font-normal">Job Type</th>
                  <th className="pb-4 font-normal">Cron (EAT)</th>
                  <th className="pb-4 font-normal">Last Run</th>
                  <th className="pb-4 font-normal">Next Run</th>
                  <th className="pb-4 font-normal">Status</th>
                  <th className="pb-4 font-normal text-right">Actions</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-slate-100 text-slate-800">
                {schedules.map((task) => (
                  <tr key={task.id} className="hover:bg-slate-50/60 transition">
                    <td className="py-4">
                      <div className="font-bold text-slate-900 text-xs">{task.name}</div>
                      <div className="text-[11px] text-slate-500 mt-0.5">{task.description}</div>
                    </td>
                    <td className="py-4 font-mono text-xs text-slate-700">{task.job_type}</td>
                    <td className="py-4 font-mono text-xs text-slate-700">{task.cron_expression}</td>
                    <td className="py-4 font-mono text-xs text-slate-500">
                      {formatDateTime(task.last_run_at)}
                    </td>
                    <td className="py-4 font-mono text-xs text-slate-600">
                      {formatDateTime(task.next_run_at)}
                    </td>
                    <td className="py-4">
                      <span
                        className={`inline-block px-3 py-1 rounded-full text-xs font-semibold ${
                          task.is_active
                            ? 'bg-emerald-100 text-emerald-800'
                            : 'bg-slate-200 text-slate-700'
                        }`}
                      >
                        {task.is_active ? 'Active' : 'Paused'}
                      </span>
                    </td>
                    <td className="py-4 text-right space-x-2 whitespace-nowrap">
                      <button
                        type="button"
                        onClick={() => handleTriggerSchedule(task)}
                        disabled={actionBusyId === `trig-${task.id}`}
                        className="inline-flex items-center space-x-1 px-3 py-1.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold transition"
                      >
                        <Play className="w-3 h-3 text-[#16A6D9]" />
                        <span>Run Now</span>
                      </button>

                      <button
                        type="button"
                        onClick={() => handleToggleSchedule(task)}
                        disabled={actionBusyId === task.id}
                        className="inline-flex items-center space-x-1 px-3 py-1.5 rounded-xl bg-slate-100 hover:bg-slate-200 text-slate-700 text-xs font-semibold transition"
                      >
                        {task.is_active ? <Pause className="w-3 h-3" /> : <Play className="w-3 h-3" />}
                        <span>{task.is_active ? 'Pause' : 'Resume'}</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {activeTab === 'rules' && (
        <div className="grid grid-cols-1 md:grid-cols-2 gap-6">
          {rules.map((rule) => (
            <div
              key={rule.id}
              className="bg-white border border-slate-200/80 rounded-3xl p-6 shadow-sm flex flex-col justify-between space-y-4"
            >
              <div className="flex items-start justify-between gap-4">
                <div>
                  <h3 className="text-base font-bold text-slate-950">{rule.name}</h3>
                  <p className="text-xs text-slate-500 mt-1">{rule.description}</p>
                  <div className="mt-2 font-mono text-[11px] text-slate-500">
                    Handler: {rule.job_type}
                  </div>
                </div>

                <button
                  type="button"
                  onClick={() => handleToggleRule(rule)}
                  disabled={actionBusyId === rule.id}
                  className={`px-3.5 py-1.5 rounded-full text-xs font-bold transition shrink-0 ${
                    rule.is_enabled
                      ? 'bg-emerald-100 text-emerald-800 hover:bg-emerald-200'
                      : 'bg-slate-200 text-slate-700 hover:bg-slate-300'
                  }`}
                >
                  {rule.is_enabled ? 'Enabled' : 'Disabled'}
                </button>
              </div>

              <div className="bg-slate-50 rounded-2xl p-3 font-mono text-[11px] text-slate-600 overflow-x-auto">
                {JSON.stringify(rule.config_json)}
              </div>
            </div>
          ))}
        </div>
      )}

      {activeTab === 'alerts' && (
        <div className="space-y-6">
          <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm flex flex-col sm:flex-row sm:items-center justify-between gap-4">
            <div>
              <div className="flex items-center space-x-2">
                <h2 className="text-lg font-bold text-slate-950">System Health &amp; Anomaly Detection</h2>
                <span
                  className={`px-2.5 py-0.5 rounded-full text-[11px] font-bold uppercase ${
                    healthAlerts?.status === 'degraded'
                      ? 'bg-rose-100 text-rose-800'
                      : 'bg-emerald-100 text-emerald-800'
                  }`}
                >
                  {healthAlerts?.status || 'healthy'}
                </span>
              </div>
              <p className="text-xs text-slate-500 mt-1">
                Monitors duplicate payment bursts, transaction amount spikes, inbound/outbound webhook failures, and dead-letter queue backlogs.
              </p>
            </div>
            <button
              type="button"
              onClick={handleRunAnomalyScan}
              disabled={isScanningAnomalies}
              className="px-4 py-2.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold flex items-center space-x-1.5"
            >
              <RefreshCw className={`w-3.5 h-3.5 ${isScanningAnomalies ? 'animate-spin' : ''}`} />
              <span>{isScanningAnomalies ? 'Scanning...' : 'Run Anomaly Scan'}</span>
            </button>
          </div>

          {healthAlerts && (
            <div className="grid grid-cols-1 md:grid-cols-4 gap-4 text-xs">
              <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
                <div className="text-slate-400 uppercase font-semibold">PostgreSQL DB</div>
                <div className="text-lg font-bold text-slate-900 mt-1">
                  {healthAlerts.database.connected ? 'Connected' : 'Unreachable'}
                </div>
                <div className="text-slate-500 mt-0.5 font-mono">{healthAlerts.database.latency_ms} ms ping</div>
              </div>
              <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
                <div className="text-slate-400 uppercase font-semibold">Inbound Webhooks (24h)</div>
                <div className="text-lg font-bold text-slate-900 mt-1">
                  {healthAlerts.webhooks_24h.inbound_total} received
                </div>
                <div className="text-slate-500 mt-0.5">{healthAlerts.webhooks_24h.inbound_errors} errors</div>
              </div>
              <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
                <div className="text-slate-400 uppercase font-semibold">Outbound Webhooks (24h)</div>
                <div className="text-lg font-bold text-slate-900 mt-1">
                  {healthAlerts.webhooks_24h.outbound_delivered} delivered
                </div>
                <div className="text-slate-500 mt-0.5">{healthAlerts.webhooks_24h.outbound_failures} failures/retrying</div>
              </div>
              <div className="bg-white border border-slate-200/80 rounded-2xl p-5 shadow-sm">
                <div className="text-slate-400 uppercase font-semibold">Open Recon Exceptions</div>
                <div className="text-lg font-bold text-slate-900 mt-1">
                  {healthAlerts.open_reconciliation_exceptions}
                </div>
                <div className="text-slate-500 mt-0.5">{healthAlerts.queue.dead_letter} dead-letter jobs</div>
              </div>
            </div>
          )}

          <div className="bg-white border border-slate-200/80 rounded-3xl p-6 sm:p-8 shadow-sm space-y-4">
            <h3 className="text-base font-bold text-slate-950">Persisted Security &amp; Anomaly Alerts</h3>
            {(!healthAlerts || healthAlerts.alerts.length === 0) ? (
              <p className="text-xs text-slate-400 py-8 text-center">
                No anomaly or fraud signals recorded. All payment, webhook, and queue pipelines are operating normally.
              </p>
            ) : (
              <div className="space-y-3 text-xs">
                {healthAlerts.alerts.map((a) => (
                  <div key={a.id} className="p-4 rounded-2xl border border-amber-200 bg-amber-50/50 space-y-1">
                    <div className="flex items-center justify-between">
                      <span className="font-bold text-slate-950">{a.subject}</span>
                      <span className="font-mono text-[11px] text-slate-500">
                        {formatDateTime(a.created_at)}
                      </span>
                    </div>
                    <p className="text-slate-700">{a.message}</p>
                    <div className="font-mono text-[10px] text-slate-500">
                      Signal: {a.event_type} · Status: {a.status}
                    </div>
                  </div>
                ))}
              </div>
            )}
          </div>
        </div>
      )}

      {/* Job Execution History Modal */}
      {selectedJob && (
        <div className="fixed inset-0 z-50 bg-slate-950/60 backdrop-blur-sm flex items-center justify-center p-4">
          <div className="bg-white rounded-3xl max-w-3xl w-full max-h-[85vh] overflow-y-auto shadow-2xl border border-slate-200 p-6 sm:p-8 space-y-6">
            <div className="flex items-start justify-between gap-4">
              <div>
                <div className="flex items-center space-x-2">
                  <span className="font-mono text-lg font-extrabold text-slate-950">
                    {selectedJob.job_type}
                  </span>
                  <span
                    className={`px-2.5 py-0.5 rounded-full text-xs font-semibold ${
                      STATUS_BADGES[selectedJob.status] || 'bg-slate-100 text-slate-700'
                    }`}
                  >
                    {selectedJob.status}
                  </span>
                </div>
                <div className="text-xs text-slate-500 font-mono mt-1">
                  Job ID: {selectedJob.id} · Attempts: {selectedJob.attempts}/{selectedJob.max_attempts}
                </div>
              </div>

              <div className="flex items-center space-x-2">
                {(selectedJob.status === 'FAILED' || selectedJob.status === 'DEAD') && (
                  <button
                    type="button"
                    onClick={() => handleRetryJob(selectedJob.id, true)}
                    disabled={actionBusyId === selectedJob.id}
                    className="px-3.5 py-1.5 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white text-xs font-bold flex items-center space-x-1.5"
                  >
                    <RotateCcw className="w-3.5 h-3.5 text-[#16A6D9]" />
                    <span>Retry Job</span>
                  </button>
                )}
                <button
                  type="button"
                  onClick={() => setSelectedJob(null)}
                  className="p-2 rounded-xl hover:bg-slate-100 text-slate-500"
                >
                  <X className="w-4 h-4" />
                </button>
              </div>
            </div>

            {selectedJob.last_error && (
              <div className="p-4 rounded-2xl bg-rose-50 border border-rose-200 text-rose-800 text-xs font-mono">
                {selectedJob.last_error}
              </div>
            )}

            <div className="grid grid-cols-1 sm:grid-cols-2 gap-4 text-xs">
              <div className="bg-slate-50 rounded-2xl p-4">
                <div className="font-bold text-slate-700 mb-1.5">Payload</div>
                <pre className="font-mono text-[11px] text-slate-600 whitespace-pre-wrap">
                  {JSON.stringify(selectedJob.payload || {}, null, 2)}
                </pre>
              </div>
              <div className="bg-slate-50 rounded-2xl p-4">
                <div className="font-bold text-slate-700 mb-1.5">Last Result</div>
                <pre className="font-mono text-[11px] text-slate-600 whitespace-pre-wrap">
                  {JSON.stringify(selectedJob.last_result || {}, null, 2)}
                </pre>
              </div>
            </div>

            <div>
              <h3 className="text-sm font-bold text-slate-900 mb-3">
                Execution Attempts ({selectedJob.runs.length})
              </h3>
              <div className="space-y-3">
                {selectedJob.runs.length === 0 ? (
                  <p className="text-xs text-slate-400">No execution attempts recorded yet.</p>
                ) : (
                  selectedJob.runs.map((run) => (
                    <div
                      key={run.id}
                      className="p-4 rounded-2xl border border-slate-200 text-xs space-y-2"
                    >
                      <div className="flex flex-wrap items-center justify-between gap-2">
                        <div className="font-mono font-bold text-slate-900">
                          Attempt #{run.attempt_number} · {run.trigger_source}
                        </div>
                        <div className="flex items-center space-x-2">
                          <span className="text-slate-500 font-mono">
                            {run.duration_ms !== null ? `${run.duration_ms}ms` : 'running'}
                          </span>
                          <span
                            className={`px-2 py-0.5 rounded-full text-[11px] font-semibold ${
                              STATUS_BADGES[run.status] || 'bg-slate-100 text-slate-700'
                            }`}
                          >
                            {run.status}
                          </span>
                        </div>
                      </div>
                      <div className="text-[11px] text-slate-500 font-mono">
                        Worker: {run.worker_id} · Started: {formatDateTime(run.started_at)}
                      </div>
                      {run.error_message && (
                        <div className="text-rose-700 font-mono bg-rose-50 p-2 rounded-xl">
                          {run.error_message}
                        </div>
                      )}
                    </div>
                  ))
                )}
              </div>
            </div>
          </div>
        </div>
      )}
    </div>
  );
};
