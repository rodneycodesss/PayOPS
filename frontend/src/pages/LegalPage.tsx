import React from 'react';
import { Link } from 'react-router-dom';
import { Scale, Shield } from 'lucide-react';
import { MarketingNavbar } from '../components/MarketingNavbar';
import { MarketingFooter } from '../components/MarketingFooter';

interface LegalPageProps {
  mode: 'privacy' | 'terms';
}

export const LegalPage: React.FC<LegalPageProps> = ({ mode }) => {
  const isPrivacy = mode === 'privacy';

  return (
    <div className="min-h-screen bg-[#080D18] text-slate-100 font-sans selection:bg-[#16A6D9] selection:text-slate-950 flex flex-col justify-between">
      <MarketingNavbar />

      <main className="max-w-4xl mx-auto px-6 py-16 sm:py-20 w-full space-y-10">
        <div className="space-y-4">
          <div className="inline-flex items-center space-x-2 px-3.5 py-1 rounded-full bg-[#16A6D9]/10 border border-[#16A6D9]/30 text-[#16A6D9] text-xs font-semibold">
            {isPrivacy ? <Shield className="w-3.5 h-3.5" /> : <Scale className="w-3.5 h-3.5" />}
            <span>{isPrivacy ? 'Data Protection Notice' : 'Master Service Terms'}</span>
          </div>
          <h1 className="text-4xl sm:text-5xl font-extrabold tracking-tight text-white">
            {isPrivacy ? 'Privacy & Data Protection Policy' : 'Terms of Service'}
          </h1>
          <p className="text-xs text-slate-400 font-mono">
            Effective Date: December 2026 · Rodstar Tech Devs Ltd (`payops.rodstartechdevs.co.ke`)
          </p>
        </div>

        <div className="rounded-3xl bg-[#0B132B] border border-slate-800 p-8 sm:p-10 space-y-8 text-sm text-slate-300 leading-relaxed">
          {isPrivacy ? (
            <>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">1. Scope &amp; Kenya Data Protection Alignment</h2>
                <p>
                  Rodstar Tech Devs Ltd processes business operational records on behalf of registered tenant organizations in alignment with the Kenya Data Protection Act, 2019. Tenants act as data controllers for their customer invoices and collection histories; Rodstar PayOps acts as the technical processor.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">2. Information We Process</h2>
                <p>
                  We store workspace metadata (business name, KRA PIN, verified user emails), financial records (sales invoices, bank statement rows imported by users, M-Pesa transaction receipts), encrypted gateway credentials (Tuma / Daraja keys and bank account references), and immutable audit logs required for reconciliation integrity.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">3. Security Safeguards &amp; Masking</h2>
                <p>
                  Credentials and settlement account numbers are encrypted at rest via Fernet (AES-CBC + HMAC-SHA256). Payer phone numbers and bank account numbers are masked in logs and webhook audit records (`2547••••5678`, `••••••••1234`), and tenant queries are fail-closed isolated by `tenant_id`.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">4. Sub-Processors &amp; Channels</h2>
                <p>
                  External channels are invoked solely for collection and notification delivery: Tuma API / Safaricom Daraja (for merchant collections), configured SMTP email relays (for OTPs, receipts, and reports), and configured HTTP SMS providers on paid tiers.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">5. Data Subject Requests</h2>
                <p>
                  To request data export, correction, or workspace deletion, contact{' '}
                  <a href="mailto:enquiries@rodstartechdevs.co.ke" className="text-[#16A6D9] underline">
                    enquiries@rodstartechdevs.co.ke
                  </a>
                  .
                </p>
              </section>
            </>
          ) : (
            <>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">1. Collections-Only Scope &amp; Zero Funds Custody</h2>
                <p>
                  Rodstar PayOps provides software automation for collections intake, invoice reconciliation, General Ledger bookkeeping, and compliance workflow tracking. Rodstar PayOps does not hold custody of merchant funds; customer M-PESA payments settle directly into the merchant&apos;s designated bank account through licensed payment gateway infrastructure.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">2. Subscriptions, Trial &amp; Monthly Volume Limits</h2>
                <p>
                  New workspaces receive a 14-day or KSh 80,000 processed collection volume free trial (Email alerts only). Paid monthly subscriptions — Starter (KSh 1,499/mo, KSh 100K volume, 500 SMS), Business (KSh 3,499/mo, KSh 500K, 1,000 SMS), Growth (KSh 6,999/mo, KSh 2M, 2,500 SMS), and Scale (KSh 14,999/mo, unlimited volume, 5,000 SMS) — apply per-workspace monthly volume and SMS allowances. Unsettled renewal invoices progress through automated dunning reminders before temporary collection restriction.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">3. KRA eTIMS Manual Review Mode Notice</h2>
                <p>
                  Unless explicitly configured with accredited KRA OSCU or VSCU credentials, eTIMS operates in Manual Review mode. Recorded references are stamped `MANUALLY_RECORDED` and never fabricated as KRA `ACCEPTED` control numbers.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">4. Account Security &amp; Acceptable Use</h2>
                <p>
                  Merchants are responsible for protecting user credentials, enabling 2FA/TOTP where appropriate, verifying webhook signing secrets, and maintaining accurate bank settlement account instructions.
                </p>
              </section>
              <section className="space-y-2">
                <h2 className="text-lg font-bold text-white">5. Governing Law &amp; Contact</h2>
                <p>
                  These terms are governed by the laws of the Republic of Kenya. Legal and billing questions may be directed to{' '}
                  <a href="mailto:enquiries@rodstartechdevs.co.ke" className="text-[#16A6D9] underline">
                    enquiries@rodstartechdevs.co.ke
                  </a>{' '}
                  or via our{' '}
                  <Link to="/contact" className="text-[#16A6D9] underline">
                    Contact Page
                  </Link>
                  .
                </p>
              </section>
            </>
          )}
        </div>
      </main>

      <MarketingFooter />
    </div>
  );
};
