import React, { useEffect, useState } from 'react';
import { Activity, CheckCircle2, AlertTriangle, RefreshCw, Clock } from 'lucide-react';
import { MarketingNavbar } from '../components/MarketingNavbar';
import { MarketingFooter } from '../components/MarketingFooter';

interface ComponentHealth {
  name: string;
  status: 'operational' | 'degraded';
  detail: string;
}

interface PublicStatusPayload {
  overall_status: 'operational' | 'degraded';
  checked_at: string;
  timezone: string;
  components: ComponentHealth[];
}

export const SystemStatusPage: React.FC = () => {
  const [data, setData] = useState<PublicStatusPayload | null>(null);
  const [isLoading, setIsLoading] = useState(true);
  const [error, setError] = useState<string | null>(null);

  const fetchStatus = async () => {
    setIsLoading(true);
    setError(null);
    try {
      const res = await fetch('/api/v1/public/system-status');
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const json: PublicStatusPayload = await res.json();
      setData(json);
    } catch (err: any) {
      setError(err.message || 'Unable to query live health endpoint.');
    } finally {
      setIsLoading(false);
    }
  };

  useEffect(() => {
    fetchStatus();
  }, []);

  return (
    <div className="min-h-screen bg-[#080D18] text-slate-100 font-sans selection:bg-[#16A6D9] selection:text-slate-950 flex flex-col justify-between">
      <MarketingNavbar />

      <main className="max-w-5xl mx-auto px-6 py-16 sm:py-20 w-full space-y-10">
        <div className="flex flex-col sm:flex-row sm:items-center justify-between gap-4">
          <div className="space-y-2">
            <div className="inline-flex items-center space-x-2 px-3 py-1 rounded-full bg-[#16A6D9]/10 border border-[#16A6D9]/30 text-[#16A6D9] text-xs font-semibold">
              <Activity className="w-3.5 h-3.5" />
              <span>Live Operational Telemetry</span>
            </div>
            <h1 className="text-4xl sm:text-5xl font-extrabold tracking-tight text-white">
              System Status
            </h1>
            <p className="text-sm text-slate-400">
              Real-time readiness of PayOps core API, PostgreSQL automation engine, M-PESA webhooks, and compliance queues.
            </p>
          </div>

          <button
            type="button"
            onClick={fetchStatus}
            disabled={isLoading}
            className="px-4 py-2.5 rounded-xl bg-[#0B132B] hover:bg-slate-800 border border-slate-700 text-xs font-bold text-white flex items-center space-x-2 self-start"
          >
            <RefreshCw className={`w-3.5 h-3.5 ${isLoading ? 'animate-spin' : ''}`} />
            <span>Refresh Telemetry</span>
          </button>
        </div>

        {/* Overall Banner */}
        <div
          className={`rounded-3xl p-6 sm:p-8 border flex flex-col sm:flex-row sm:items-center justify-between gap-4 ${
            error || data?.overall_status === 'degraded'
              ? 'bg-amber-950/30 border-amber-700/50 text-amber-200'
              : 'bg-emerald-950/30 border-emerald-700/40 text-emerald-200'
          }`}
        >
          <div className="flex items-center space-x-3">
            {error || data?.overall_status === 'degraded' ? (
              <AlertTriangle className="w-7 h-7 text-amber-400 shrink-0" />
            ) : (
              <CheckCircle2 className="w-7 h-7 text-emerald-400 shrink-0" />
            )}
            <div>
              <div className="text-lg font-extrabold text-white">
                {error
                  ? 'Telemetry Check Interrupted'
                  : data?.overall_status === 'degraded'
                  ? 'Degraded Performance Detected'
                  : 'All Systems Operational'}
              </div>
              <div className="text-xs text-slate-300 mt-0.5">
                {error || 'All API, ledger, scheduling, and payment webhook services are healthy.'}
              </div>
            </div>
          </div>

          {data?.checked_at && (
            <div className="text-xs font-mono text-slate-400 flex items-center space-x-1.5 shrink-0">
              <Clock className="w-3.5 h-3.5" />
              <span>{new Date(data.checked_at).toLocaleString('en-KE')}</span>
            </div>
          )}
        </div>

        {/* Component Breakdown */}
        <div className="bg-[#0B132B] border border-slate-800 rounded-3xl divide-y divide-slate-800/80 overflow-hidden">
          {(data?.components || []).map((comp) => (
            <div key={comp.name} className="p-6 flex flex-col sm:flex-row sm:items-center justify-between gap-3">
              <div>
                <h2 className="text-sm font-bold text-white">{comp.name}</h2>
                <p className="text-xs text-slate-400 mt-0.5 font-mono">{comp.detail}</p>
              </div>
              <span
                className={`px-3 py-1 rounded-full text-xs font-bold uppercase tracking-wider self-start sm:self-center ${
                  comp.status === 'operational'
                    ? 'bg-emerald-500/15 text-emerald-400 border border-emerald-500/30'
                    : 'bg-amber-500/15 text-amber-400 border border-amber-500/30'
                }`}
              >
                {comp.status}
              </span>
            </div>
          ))}
        </div>
      </main>

      <MarketingFooter />
    </div>
  );
};
