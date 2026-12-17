import React, { useState } from 'react';
import { Link } from 'react-router-dom';
import {
  Check,
  CheckCircle2,
  Clock,
  Copy,
  Globe,
  Mail,
  MapPin,
  Send,
  ShieldAlert,
  Sparkles,
} from 'lucide-react';
import { MarketingNavbar } from '../components/MarketingNavbar';
import { MarketingFooter } from '../components/MarketingFooter';
import { apiRequest } from '../services/api';

export const ContactPage: React.FC = () => {
  const [inquiryType, setInquiryType] = useState<'CONTACT' | 'SUPPORT' | 'ENTERPRISE' | 'SECURITY'>('CONTACT');
  const [businessName, setBusinessName] = useState('');
  const [fullName, setFullName] = useState('');
  const [email, setEmail] = useState('');
  const [phone, setPhone] = useState('');
  const [topic, setTopic] = useState('Sales & Guided Onboarding');
  const [message, setMessage] = useState('');

  const [isSubmitting, setIsSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [submittedRef, setSubmittedRef] = useState<string | null>(null);
  const [copied, setCopied] = useState(false);

  const handleCopy = () => {
    navigator.clipboard?.writeText('enquiries@rodstartechdevs.co.ke');
    setCopied(true);
    setTimeout(() => setCopied(false), 2500);
  };

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault();
    setError(null);
    setIsSubmitting(true);
    try {
      const res = await apiRequest<{ reference_id: string }>('/public/contact', {
        method: 'POST',
        body: JSON.stringify({
          inquiry_type: inquiryType,
          business_name: businessName.trim() || undefined,
          full_name: fullName.trim() || undefined,
          email: email.trim(),
          phone: phone.trim() || undefined,
          topic: topic.trim() || undefined,
          message: message.trim(),
        }),
      });
      setSubmittedRef(res.reference_id);
      setMessage('');
    } catch (err: any) {
      setError(err.message || 'Unable to submit message. Please email enquiries@rodstartechdevs.co.ke directly.');
    } finally {
      setIsSubmitting(false);
    }
  };

  return (
    <div className="min-h-screen bg-[#080D18] text-slate-100 font-sans selection:bg-[#16A6D9] selection:text-slate-950 flex flex-col justify-between">
      <MarketingNavbar />

      <main className="max-w-7xl mx-auto px-6 py-16 sm:py-20 w-full space-y-14">
        {/* Header */}
        <div className="max-w-3xl space-y-4">
          <div className="inline-flex items-center space-x-2 px-3.5 py-1 rounded-full bg-[#16A6D9]/10 border border-[#16A6D9]/30 text-[#16A6D9] text-xs font-semibold">
            <Mail className="w-3.5 h-3.5" />
            <span>Sales, Onboarding &amp; Support</span>
          </div>
          <h1 className="text-4xl sm:text-6xl font-extrabold tracking-tight text-white">
            Talk directly with <span className="text-[#16A6D9]">Rodstar PayOps.</span>
          </h1>
          <p className="text-base sm:text-lg text-slate-400 leading-relaxed">
            Questions about Tuma M-PESA settlement setup, multi-branch pricing, KRA eTIMS OSCU/VSCU readiness, or accounting firm partnerships? Send us a note below.
          </p>
        </div>

        <div className="grid grid-cols-1 lg:grid-cols-12 gap-10 items-start">
          {/* Left: Direct Contacts & Hours (5 cols) */}
          <div className="lg:col-span-5 space-y-6">
            <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-5">
              <h2 className="text-lg font-bold text-white">Direct Contact Channels</h2>

              <div className="space-y-4 text-sm">
                <div className="p-4 rounded-2xl bg-[#080D18] border border-slate-800/80 space-y-2">
                  <div className="text-xs uppercase tracking-wider text-slate-400 font-semibold">
                    General, Sales &amp; Support Email
                  </div>
                  <div className="flex items-center justify-between gap-2">
                    <a
                      href="mailto:enquiries@rodstartechdevs.co.ke"
                      className="font-mono text-sm text-[#16A6D9] hover:underline truncate"
                    >
                      enquiries@rodstartechdevs.co.ke
                    </a>
                    <button
                      type="button"
                      onClick={handleCopy}
                      className="px-2.5 py-1 rounded-lg bg-slate-900 hover:bg-slate-800 border border-slate-700 text-xs text-slate-200 inline-flex items-center space-x-1 shrink-0"
                    >
                      {copied ? (
                        <>
                          <Check className="w-3.5 h-3.5 text-emerald-400" />
                          <span className="text-emerald-400">Copied</span>
                        </>
                      ) : (
                        <>
                          <Copy className="w-3.5 h-3.5" />
                          <span>Copy</span>
                        </>
                      )}
                    </button>
                  </div>
                </div>

                <div className="p-4 rounded-2xl bg-[#080D18] border border-slate-800/80 flex items-start space-x-3">
                  <MapPin className="w-4 h-4 text-[#16A6D9] mt-0.5 shrink-0" />
                  <div>
                    <div className="font-semibold text-white">Location &amp; Market</div>
                    <div className="text-xs text-slate-400 mt-0.5">
                      Nairobi, Kenya · Built for Kenyan SMEs &amp; Finance Teams
                    </div>
                  </div>
                </div>

                <div className="p-4 rounded-2xl bg-[#080D18] border border-slate-800/80 flex items-start space-x-3">
                  <Clock className="w-4 h-4 text-emerald-400 mt-0.5 shrink-0" />
                  <div>
                    <div className="font-semibold text-white">Operations &amp; Support Hours</div>
                    <div className="text-xs text-slate-400 mt-0.5">
                      Monday – Friday · 08:00 – 17:30 EAT (UTC+3)
                    </div>
                  </div>
                </div>

                <div className="p-4 rounded-2xl bg-[#080D18] border border-slate-800/80 flex items-start space-x-3">
                  <ShieldAlert className="w-4 h-4 text-amber-400 mt-0.5 shrink-0" />
                  <div>
                    <div className="font-semibold text-white">Security &amp; Vulnerability Disclosure</div>
                    <div className="text-xs text-slate-400 mt-0.5">
                      Select "Security" in the form or email{' '}
                      <a
                        href="mailto:enquiries@rodstartechdevs.co.ke?subject=Security%20Disclosure%20-%20PayOps"
                        className="text-[#16A6D9] hover:underline"
                      >
                        enquiries@rodstartechdevs.co.ke
                      </a>
                      .
                    </div>
                  </div>
                </div>

                <div className="p-4 rounded-2xl bg-[#080D18] border border-slate-800/80 flex items-start space-x-3">
                  <Globe className="w-4 h-4 text-slate-400 mt-0.5 shrink-0" />
                  <div>
                    <div className="font-semibold text-white">Rodstar Tech Devs Ltd</div>
                    <a
                      href="https://rodstartechdevs.co.ke"
                      target="_blank"
                      rel="noreferrer"
                      className="text-xs text-[#16A6D9] hover:underline mt-0.5 inline-block"
                    >
                      https://rodstartechdevs.co.ke
                    </a>
                  </div>
                </div>
              </div>

              <div className="pt-2 border-t border-slate-800 flex flex-wrap gap-3 text-xs">
                <Link
                  to="/early-access"
                  className="px-4 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-700 text-white font-semibold"
                >
                  Request Early Access
                </Link>
                <Link
                  to="/status"
                  className="px-4 py-2 rounded-xl bg-slate-900 hover:bg-slate-800 border border-slate-700 text-slate-300 font-semibold flex items-center space-x-1.5"
                >
                  <Sparkles className="w-3.5 h-3.5 text-emerald-400" />
                  <span>Check System Status</span>
                </Link>
              </div>
            </div>
          </div>

          {/* Right: Interactive Inquiry Form (7 cols) */}
          <div className="lg:col-span-7 bg-white text-slate-900 rounded-3xl p-8 sm:p-10 shadow-2xl">
            {submittedRef ? (
              <div className="py-10 text-center space-y-5">
                <div className="w-14 h-14 rounded-2xl bg-emerald-100 text-emerald-700 flex items-center justify-center mx-auto">
                  <CheckCircle2 className="w-8 h-8" />
                </div>
                <div className="space-y-2">
                  <h2 className="text-2xl font-extrabold text-slate-950">Inquiry Received</h2>
                  <p className="text-sm text-slate-600 max-w-md mx-auto">
                    Reference <span className="font-mono font-bold text-slate-950">{submittedRef}</span> has been logged for{' '}
                    <span className="font-semibold">{email}</span>. Our Nairobi operations team will follow up shortly.
                  </p>
                </div>
                <button
                  type="button"
                  onClick={() => setSubmittedRef(null)}
                  className="px-6 py-3 rounded-xl bg-[#080D18] text-white text-xs font-bold"
                >
                  Send Another Message
                </button>
              </div>
            ) : (
              <form onSubmit={handleSubmit} className="space-y-5 text-sm">
                <div>
                  <h2 className="text-2xl font-extrabold text-slate-950">Send us a message</h2>
                  <p className="text-xs text-slate-500 mt-1">
                    Routes directly to Rodstar PayOps engineering &amp; merchant operations.
                  </p>
                </div>

                {error && (
                  <div className="p-3.5 rounded-xl bg-rose-50 border border-rose-200 text-rose-700 text-xs">
                    {error}
                  </div>
                )}

                <div className="grid grid-cols-2 sm:grid-cols-4 gap-2 text-xs">
                  {(
                    [
                      ['CONTACT', 'Sales / General'],
                      ['SUPPORT', 'Tech Support'],
                      ['ENTERPRISE', 'Partner / Scale'],
                      ['SECURITY', 'Security'],
                    ] as const
                  ).map(([val, label]) => (
                    <button
                      key={val}
                      type="button"
                      onClick={() => {
                        setInquiryType(val);
                        setTopic(label);
                      }}
                      className={`py-2.5 px-3 rounded-xl border font-bold transition ${
                        inquiryType === val
                          ? 'bg-[#080D18] text-white border-[#080D18]'
                          : 'bg-slate-50 text-slate-700 border-slate-200 hover:bg-slate-100'
                      }`}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  <div>
                    <label className="block text-xs font-semibold text-slate-700 mb-1.5">
                      Full Name
                    </label>
                    <input
                      type="text"
                      required
                      value={fullName}
                      onChange={(e) => setFullName(e.target.value)}
                      placeholder="e.g. Wanjiku Kamau"
                      className="w-full px-4 py-2.5 rounded-xl border border-slate-300 focus:outline-none focus:border-[#16A6D9]"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-slate-700 mb-1.5">
                      Business / Organization
                    </label>
                    <input
                      type="text"
                      required
                      value={businessName}
                      onChange={(e) => setBusinessName(e.target.value)}
                      placeholder="e.g. Acme Kenya Ltd"
                      className="w-full px-4 py-2.5 rounded-xl border border-slate-300 focus:outline-none focus:border-[#16A6D9]"
                    />
                  </div>
                </div>

                <div className="grid grid-cols-1 sm:grid-cols-2 gap-4">
                  <div>
                    <label className="block text-xs font-semibold text-slate-700 mb-1.5">
                      Work Email
                    </label>
                    <input
                      type="email"
                      required
                      value={email}
                      onChange={(e) => setEmail(e.target.value)}
                      placeholder="finance@company.co.ke"
                      className="w-full px-4 py-2.5 rounded-xl border border-slate-300 focus:outline-none focus:border-[#16A6D9]"
                    />
                  </div>
                  <div>
                    <label className="block text-xs font-semibold text-slate-700 mb-1.5">
                      Phone Number (Kenya / International)
                    </label>
                    <input
                      type="tel"
                      value={phone}
                      onChange={(e) => setPhone(e.target.value)}
                      placeholder="+254 712 345 678"
                      className="w-full px-4 py-2.5 rounded-xl border border-slate-300 focus:outline-none focus:border-[#16A6D9] font-mono"
                    />
                  </div>
                </div>

                <div>
                  <label className="block text-xs font-semibold text-slate-700 mb-1.5">
                    Message
                  </label>
                  <textarea
                    rows={4}
                    required
                    value={message}
                    onChange={(e) => setMessage(e.target.value)}
                    placeholder="Tell us about your monthly collection volume, bank/M-Pesa setup, or integration questions..."
                    className="w-full px-4 py-3 rounded-xl border border-slate-300 focus:outline-none focus:border-[#16A6D9]"
                  />
                </div>

                <button
                  type="submit"
                  disabled={isSubmitting}
                  className="w-full py-3.5 px-6 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white font-bold text-sm transition flex items-center justify-center space-x-2 shadow-lg"
                >
                  <Send className="w-4 h-4 text-[#16A6D9]" />
                  <span>{isSubmitting ? 'Sending Inquiry...' : 'Submit Inquiry'}</span>
                </button>
              </form>
            )}
          </div>
        </div>
      </main>

      <MarketingFooter />
    </div>
  );
};
