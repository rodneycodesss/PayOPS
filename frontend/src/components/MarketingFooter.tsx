import React, { useEffect, useState } from 'react';
import { Link, useNavigate } from 'react-router-dom';
import {
  ArrowRight,
  ArrowUp,
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Globe,
  Loader2,
  Lock,
  Mail,
  MapPin,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import { Logo } from './Logo';
import { useAuth } from '../features/auth/AuthContext';
import { apiRequest } from '../services/api';

interface SystemStatusSummary {
  overall_status: 'operational' | 'degraded';
  checked_at: string;
}

export const MarketingFooter: React.FC = () => {
  const navigate = useNavigate();
  const { demoLogin } = useAuth();
  const [isDemoLoading, setIsDemoLoading] = useState(false);
  const [copiedEmail, setCopiedEmail] = useState(false);
  const [systemStatus, setSystemStatus] = useState<'operational' | 'degraded'>('operational');

  // Footer quick newsletter / onboarding inquiry widget
  const [updateEmail, setUpdateEmail] = useState('');
  const [isSubmittingUpdate, setIsSubmittingUpdate] = useState(false);
  const [updateConfirmation, setUpdateConfirmation] = useState<string | null>(null);
  const [updateError, setUpdateError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    fetch('/api/v1/public/system-status')
      .then((res) => (res.ok ? res.json() : null))
      .then((data: SystemStatusSummary | null) => {
        if (active && data?.overall_status) {
          setSystemStatus(data.overall_status);
        }
      })
      .catch(() => {
        // Keep calm operational default when offline in static preview
      });
    return () => {
      active = false;
    };
  }, []);

  const handleCopyEmail = () => {
    navigator.clipboard?.writeText('enquiries@rodstartechdevs.co.ke');
    setCopiedEmail(true);
    setTimeout(() => setCopiedEmail(false), 2500);
  };

  const handleDemoLaunch = async () => {
    try {
      setIsDemoLoading(true);
      await demoLogin();
      navigate('/');
    } catch {
      navigate('/login');
    } finally {
      setIsDemoLoading(false);
    }
  };

  const handleSubscribeUpdates = async (e: React.FormEvent) => {
    e.preventDefault();
    if (!updateEmail.trim()) return;
    setIsSubmittingUpdate(true);
    setUpdateError(null);
    setUpdateConfirmation(null);
    try {
      const res = await apiRequest<{ reference_id: string }>('/public/contact', {
        method: 'POST',
        body: JSON.stringify({
          inquiry_type: 'UPDATES',
          email: updateEmail.trim(),
          topic: 'Onboarding & Product Updates',
          message: 'Requested product & onboarding updates from website footer.',
        }),
      });
      setUpdateConfirmation(`Subscribed (${res.reference_id})`);
      setUpdateEmail('');
    } catch (err: any) {
      setUpdateError(err.message || 'Unable to submit right now.');
    } finally {
      setIsSubmittingUpdate(false);
    }
  };

  const scrollToTop = () => {
    window.scrollTo({ top: 0, behavior: 'smooth' });
  };

  const currentYear = new Date().getFullYear();

  return (
    <footer className="relative bg-[#060A14] text-slate-300 border-t border-slate-800/80 overflow-hidden font-sans">
      {/* Subtle Top Cyan Horizon Beam */}
      <div className="absolute top-0 left-0 right-0 h-[1px] bg-gradient-to-r from-transparent via-[#16A6D9]/50 to-transparent" />
      <div className="absolute -bottom-32 left-1/3 w-[520px] h-[240px] bg-[#16A6D9]/5 rounded-full blur-[120px] pointer-events-none" />

      <div className="max-w-7xl mx-auto px-6 pt-16 pb-10 relative z-10 space-y-14">
        {/* Top Action & Operational Status Strip */}
        <div className="rounded-3xl bg-[#0B132B]/90 border border-slate-800/90 p-6 sm:p-8 flex flex-col lg:flex-row lg:items-center justify-between gap-6 shadow-xl">
          <div className="space-y-2 max-w-2xl">
            <div className="inline-flex items-center space-x-2 text-xs font-semibold">
              <Link
                to="/status"
                className="inline-flex items-center space-x-2 px-3 py-1 rounded-full bg-[#080D18] border border-slate-700/80 hover:border-[#16A6D9]/50 transition"
              >
                <span className="relative flex h-2 w-2">
                  <span
                    className={`animate-ping absolute inline-flex h-full w-full rounded-full opacity-75 ${
                      systemStatus === 'operational' ? 'bg-emerald-400' : 'bg-amber-400'
                    }`}
                  />
                  <span
                    className={`relative inline-flex rounded-full h-2 w-2 ${
                      systemStatus === 'operational' ? 'bg-emerald-500' : 'bg-amber-500'
                    }`}
                  />
                </span>
                <span className="text-slate-200">
                  {systemStatus === 'operational'
                    ? 'All PayOps Systems Operational'
                    : 'Partial Service Degradation'}
                </span>
              </Link>
              <span className="text-slate-500 hidden sm:inline">·</span>
              <span className="text-slate-400 hidden sm:inline">Africa/Nairobi (EAT)</span>
            </div>

            <h3 className="text-xl sm:text-2xl font-extrabold text-white tracking-tight">
              Ready to automate your M-PESA collections and ledger?
            </h3>
            <p className="text-xs sm:text-sm text-slate-400">
              Start with a 14-day / KSh 80,000 free trial or explore the interactive demo sandbox in seconds.
            </p>
          </div>

          <div className="flex flex-wrap items-center gap-3 shrink-0">
            <button
              type="button"
              onClick={handleDemoLaunch}
              disabled={isDemoLoading}
              className="px-5 py-3 rounded-xl bg-[#080D18] hover:bg-slate-900 border border-slate-700 hover:border-[#16A6D9]/60 text-white text-xs sm:text-sm font-semibold transition flex items-center space-x-2"
            >
              {isDemoLoading ? (
                <Loader2 className="w-4 h-4 animate-spin text-[#16A6D9]" />
              ) : (
                <Sparkles className="w-4 h-4 text-[#16A6D9]" />
              )}
              <span>{isDemoLoading ? 'Opening Demo...' : 'Try Live Demo'}</span>
            </button>

            <Link
              to="/register"
              className="px-5 py-3 rounded-xl bg-[#16A6D9] hover:bg-[#1392C0] text-slate-950 text-xs sm:text-sm font-extrabold transition flex items-center space-x-1.5 shadow-lg shadow-[#16A6D9]/20"
            >
              <span>Create Workspace</span>
              <ArrowRight className="w-4 h-4" />
            </Link>
          </div>
        </div>

        {/* Main 12-Column Footer Directory */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-12 gap-10">
          {/* Brand & Direct Contacts (4 cols) */}
          <div className="lg:col-span-4 space-y-5">
            <Link to="/" className="inline-block">
              <Logo variant="full" size="md" theme="dark" />
            </Link>

            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed max-w-sm">
              Collections-first financial operations for Kenyan businesses. Direct bank settlement via Tuma &amp; Daraja, deterministic 5-tier reconciliation, immutable GL, and eTIMS compliance tracking.
            </p>

            {/* Authentic Contact Card */}
            <div className="rounded-2xl bg-[#0B132B]/70 border border-slate-800/80 p-4 space-y-2.5 text-xs">
              <div className="flex items-center justify-between gap-2">
                <a
                  href="mailto:enquiries@rodstartechdevs.co.ke"
                  className="inline-flex items-center space-x-2 text-slate-200 hover:text-[#16A6D9] font-medium transition truncate"
                >
                  <Mail className="w-3.5 h-3.5 text-[#16A6D9] shrink-0" />
                  <span className="truncate">enquiries@rodstartechdevs.co.ke</span>
                </a>
                <button
                  type="button"
                  onClick={handleCopyEmail}
                  title="Copy email address"
                  className="px-2 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700/80 text-[11px] text-slate-300 inline-flex items-center space-x-1 shrink-0"
                >
                  {copiedEmail ? (
                    <>
                      <Check className="w-3 h-3 text-emerald-400" />
                      <span className="text-emerald-400">Copied</span>
                    </>
                  ) : (
                    <>
                      <Copy className="w-3 h-3" />
                      <span>Copy</span>
                    </>
                  )}
                </button>
              </div>

              <div className="flex items-center space-x-2 text-slate-400">
                <MapPin className="w-3.5 h-3.5 text-slate-500 shrink-0" />
                <span>Nairobi, Kenya · Serving East African SMEs</span>
              </div>

              <div className="flex items-center space-x-2 text-slate-400">
                <Clock className="w-3.5 h-3.5 text-slate-500 shrink-0" />
                <span>Support Desk: Mon–Fri, 08:00–17:30 EAT</span>
              </div>

              <div className="flex items-center space-x-2 text-slate-400">
                <Globe className="w-3.5 h-3.5 text-slate-500 shrink-0" />
                <a
                  href="https://rodstartechdevs.co.ke"
                  target="_blank"
                  rel="noreferrer"
                  className="hover:text-white underline underline-offset-2"
                >
                  rodstartechdevs.co.ke
                </a>
                <span className="text-slate-600">·</span>
                <Link to="/contact" className="text-[#16A6D9] hover:underline font-semibold">
                  Open Contact Form →
                </Link>
              </div>
            </div>
          </div>

          {/* Product Column (2 cols) */}
          <div className="lg:col-span-2 space-y-4">
            <h4 className="text-xs font-bold uppercase tracking-wider text-white">Platform</h4>
            <ul className="space-y-2.5 text-xs sm:text-sm text-slate-400">
              <li>
                <Link to="/product" className="hover:text-[#16A6D9] transition">
                  Product Overview
                </Link>
              </li>
              <li>
                <Link to="/#how-it-works" className="hover:text-[#16A6D9] transition">
                  How It Works
                </Link>
              </li>
              <li>
                <Link to="/pricing" className="hover:text-[#16A6D9] transition">
                  Pricing &amp; Plans
                </Link>
              </li>
              <li>
                <Link to="/early-access" className="hover:text-[#16A6D9] transition">
                  Early Access
                </Link>
              </li>
              <li>
                <Link to="/login" className="hover:text-[#16A6D9] transition">
                  Workspace Login
                </Link>
              </li>
              <li>
                <Link to="/register" className="hover:text-[#16A6D9] transition">
                  Create Free Trial
                </Link>
              </li>
            </ul>
          </div>

          {/* Trust & Governance Column (3 cols) */}
          <div className="lg:col-span-3 space-y-4">
            <h4 className="text-xs font-bold uppercase tracking-wider text-white">
              Compliance, Support &amp; Legal
            </h4>
            <ul className="space-y-2.5 text-xs sm:text-sm text-slate-400">
              <li>
                <Link to="/contact" className="hover:text-[#16A6D9] transition">
                  Contact Sales &amp; Support
                </Link>
              </li>
              <li>
                <Link to="/security" className="hover:text-[#16A6D9] transition">
                  Security &amp; Cryptography
                </Link>
              </li>
              <li>
                <Link to="/compliance" className="hover:text-[#16A6D9] transition">
                  KRA eTIMS &amp; Ledger Governance
                </Link>
              </li>
              <li>
                <Link to="/status" className="hover:text-[#16A6D9] transition">
                  Live System Status
                </Link>
              </li>
              <li>
                <Link to="/privacy" className="hover:text-[#16A6D9] transition">
                  Privacy Policy (KDPA 2019)
                </Link>
              </li>
              <li>
                <Link to="/terms" className="hover:text-[#16A6D9] transition">
                  Terms of Service
                </Link>
              </li>
            </ul>
          </div>

          {/* Quick Updates & Trust Badges (3 cols) */}
          <div className="lg:col-span-3 space-y-4">
            <h4 className="text-xs font-bold uppercase tracking-wider text-white">
              Onboarding &amp; Release Notes
            </h4>
            <p className="text-xs text-slate-400 leading-relaxed">
              Leave your work email for PayOps release updates, eTIMS OSCU/VSCU rollout notices, or guided onboarding.
            </p>

            <form onSubmit={handleSubscribeUpdates} className="space-y-2">
              <div className="flex items-center gap-2">
                <input
                  type="email"
                  required
                  value={updateEmail}
                  onChange={(e) => setUpdateEmail(e.target.value)}
                  placeholder="finance@company.co.ke"
                  className="w-full min-w-0 px-3.5 py-2.5 rounded-xl bg-[#0B132B] border border-slate-700/80 text-xs text-white placeholder-slate-500 focus:outline-none focus:border-[#16A6D9]"
                />
                <button
                  type="submit"
                  disabled={isSubmittingUpdate}
                  className="px-4 py-2.5 rounded-xl bg-[#16A6D9] hover:bg-[#1392C0] text-slate-950 text-xs font-bold transition shrink-0"
                >
                  {isSubmittingUpdate ? '...' : 'Join'}
                </button>
              </div>
              {updateConfirmation && (
                <div className="flex items-center space-x-1.5 text-[11px] text-emerald-400 font-medium">
                  <CheckCircle2 className="w-3.5 h-3.5 shrink-0" />
                  <span>{updateConfirmation}</span>
                </div>
              )}
              {updateError && (
                <div className="text-[11px] text-rose-400">{updateError}</div>
              )}
            </form>

            {/* Security / Architecture Pills */}
            <div className="pt-2 flex flex-wrap gap-2 text-[10px] font-mono text-slate-400">
              <span className="inline-flex items-center space-x-1 px-2.5 py-1 rounded-lg bg-[#0B132B] border border-slate-800">
                <ShieldCheck className="w-3 h-3 text-emerald-400" />
                <span>Direct Bank Settlement</span>
              </span>
              <span className="inline-flex items-center space-x-1 px-2.5 py-1 rounded-lg bg-[#0B132B] border border-slate-800">
                <Lock className="w-3 h-3 text-[#16A6D9]" />
                <span>Argon2id + Fernet</span>
              </span>
            </div>
          </div>
        </div>

        {/* Bottom Copyright & Compliance Bar */}
        <div className="pt-8 border-t border-slate-800/80 flex flex-col lg:flex-row lg:items-center justify-between gap-4 text-xs text-slate-500">
          <div className="space-y-1">
            <div>
              © {currentYear} Rodstar Tech Devs Ltd · Built for Kenya fintech operations at{' '}
              <span className="text-slate-300 font-mono">payops.rodstartechdevs.co.ke</span>
            </div>
            <div className="text-[11px] text-slate-500">
              Collections-only SaaS with zero funds custody. eTIMS currently runs in verified Manual Review mode until accredited KRA OSCU/VSCU credentials are connected.
            </div>
          </div>

          <div className="flex flex-wrap items-center gap-4 shrink-0">
            <Link to="/privacy" className="hover:text-slate-200 transition">
              Privacy
            </Link>
            <Link to="/terms" className="hover:text-slate-200 transition">
              Terms
            </Link>
            <Link to="/security" className="hover:text-slate-200 transition">
              Security
            </Link>
            <Link to="/contact" className="hover:text-slate-200 transition">
              Contact
            </Link>
            <button
              type="button"
              onClick={scrollToTop}
              className="inline-flex items-center space-x-1 px-3 py-1.5 rounded-lg bg-[#0B132B] hover:bg-slate-800 border border-slate-800 text-slate-300 hover:text-white transition"
            >
              <span>Top</span>
              <ArrowUp className="w-3 h-3" />
            </button>
          </div>
        </div>
      </div>
    </footer>
  );
};
