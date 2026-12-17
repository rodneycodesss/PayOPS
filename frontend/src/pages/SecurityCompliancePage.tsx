import React from 'react';
import { Link } from 'react-router-dom';
import {
  FileCheck2,
  KeyRound,
  Layers,
  Lock,
  ShieldCheck,
  Webhook,
} from 'lucide-react';
import { MarketingNavbar } from '../components/MarketingNavbar';
import { MarketingFooter } from '../components/MarketingFooter';

interface SecurityComplianceProps {
  section?: 'security' | 'compliance';
}

export const SecurityCompliancePage: React.FC<SecurityComplianceProps> = ({
  section = 'security',
}) => {
  return (
    <div className="min-h-screen bg-[#080D18] text-slate-100 font-sans selection:bg-[#16A6D9] selection:text-slate-950 flex flex-col justify-between">
      <MarketingNavbar />

      <main className="max-w-7xl mx-auto px-6 py-16 sm:py-20 w-full space-y-16">
        {/* Header */}
        <div className="max-w-3xl space-y-4">
          <div className="inline-flex items-center space-x-2 px-3.5 py-1 rounded-full bg-[#16A6D9]/10 border border-[#16A6D9]/30 text-[#16A6D9] text-xs font-semibold">
            <ShieldCheck className="w-3.5 h-3.5" />
            <span>
              {section === 'compliance'
                ? 'KRA eTIMS & Financial Controls'
                : 'Security Architecture & Governance'}
            </span>
          </div>

          <h1 className="text-4xl sm:text-6xl font-extrabold tracking-tight text-white">
            {section === 'compliance' ? (
              <>
                Zero fake compliance. <span className="text-[#16A6D9]">Audit-first books.</span>
              </>
            ) : (
              <>
                Fintech-grade security <span className="text-[#16A6D9]">by architecture.</span>
              </>
            )}
          </h1>

          <p className="text-base sm:text-lg text-slate-400 leading-relaxed">
            Rodstar PayOps operates a collections-only architecture with zero funds custody. Customer M-PESA payments settle directly into your Kenyan commercial bank account while every event leaves an immutable audit trail.
          </p>
        </div>

        {/* 6 Security & Compliance Pillars */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-3 gap-6">
          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <KeyRound className="w-6 h-6 text-[#16A6D9]" />
            <h2 className="text-lg font-bold text-white">Identity &amp; Access Controls</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              Argon2id password hashing, short-lived JWT access tokens, single-use refresh token rotation with family reuse revocation, 6-digit email OTP / magic links, TOTP MFA, and granular 6-role RBAC (`owner`, `finance_admin`, `accountant`, `cashier`, `auditor`, `viewer`).
            </p>
          </div>

          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <Lock className="w-6 h-6 text-emerald-400" />
            <h2 className="text-lg font-bold text-white">Encryption &amp; Data Masking</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              Gateway credentials (Tuma API keys, Daraja secrets, webhook signing keys) and bank settlement account numbers are encrypted at rest with Fernet (AES-CBC + HMAC-SHA256) and masked in UI/audit responses.
            </p>
          </div>

          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <Layers className="w-6 h-6 text-[#16A6D9]" />
            <h2 className="text-lg font-bold text-white">Fail-Closed Tenant Isolation</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              Every financial record is scoped strictly by authenticated `tenant_id`. Cross-tenant resource lookups fail closed with 404 without leaking record existence or metadata across workspaces.
            </p>
          </div>

          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <FileCheck2 className="w-6 h-6 text-emerald-400" />
            <h2 className="text-lg font-bold text-white">KRA eTIMS Manual Review Invariant</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              PayOps never stamps an invoice as "ACCEPTED" or synthesizes KRA control numbers without an authentic cryptographic response from a configured OSCU/VSCU adapter. Manual portal filings stay labeled `MANUALLY_RECORDED`.
            </p>
          </div>

          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <Webhook className="w-6 h-6 text-[#16A6D9]" />
            <h2 className="text-lg font-bold text-white">Webhook Authenticity &amp; SSRF Guards</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              Inbound callbacks store raw payloads first before processing; outbound tenant webhooks sign every payload with `X-PayOps-Signature` HMAC-SHA256 headers and block private/metadata IP targets.
            </p>
          </div>

          <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-7 space-y-3">
            <ShieldCheck className="w-6 h-6 text-amber-400" />
            <h2 className="text-lg font-bold text-white">Immutable Ledger &amp; Anomaly Alerts</h2>
            <p className="text-xs sm:text-sm text-slate-400 leading-relaxed">
              Every General Ledger posting enforces `SUM(Debits) == SUM(Credits)`. Corrections require balanced reversing entries, while scheduled scanners flag duplicate bursts and transaction spikes.
            </p>
          </div>
        </div>

        {/* Callout CTA */}
        <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-8 flex flex-col md:flex-row md:items-center justify-between gap-6">
          <div className="space-y-1">
            <h3 className="text-xl font-bold text-white">Need a security questionnaire or compliance review?</h3>
            <p className="text-sm text-slate-400">
              Contact <span className="font-mono text-[#16A6D9]">enquiries@rodstartechdevs.co.ke</span> for architecture documentation or vulnerability reporting.
            </p>
          </div>
          <Link
            to="/contact"
            className="px-6 py-3 rounded-xl bg-[#16A6D9] hover:bg-[#1392C0] text-slate-950 font-bold text-sm transition shrink-0"
          >
            Contact Security &amp; Ops
          </Link>
        </div>
      </main>

      <MarketingFooter />
    </div>
  );
};
