import React from 'react';
import { Link } from 'react-router-dom';
import { Check } from 'lucide-react';
import { MarketingNavbar } from '../components/MarketingNavbar';

export const PricingPage: React.FC = () => {
  const tiers = [
    {
      name: 'Starter',
      badge: 'Small Businesses',
      price: 'KSh 1,499',
      subtitle: 'For early businesses getting collections and reconciliation off spreadsheets.',
      featured: false,
      ctaLabel: 'Start 14-day free trial',
      ctaLink: '/register',
      features: [
        'Up to KSh 100,000 monthly collection volume',
        '500 transactional SMS / month + unlimited Email',
        'Automated M-PESA STK Push & C2B ingestion',
        '5-tier reconciliation & double-entry ledger',
      ],
    },
    {
      name: 'Business',
      badge: 'Most Teams',
      price: 'KSh 3,499',
      subtitle: 'Automated reminders, scheduled exports, bank CSVs, and webhook integrations.',
      featured: true,
      ctaLabel: 'Start 14-day free trial',
      ctaLink: '/register',
      features: [
        'Up to KSh 500,000 monthly collection volume',
        '1,000 transactional SMS / month',
        'Multi-bank CSV import & EOD drift checks',
        'Scheduled PDF/CSV reports & signed webhooks',
      ],
    },
    {
      name: 'Growth',
      badge: 'Scaling Ops',
      price: 'KSh 6,999',
      subtitle: 'High-volume collections, anomaly alerts, and multi-user finance approvals.',
      featured: false,
      ctaLabel: 'Start 14-day free trial',
      ctaLink: '/register',
      features: [
        'Up to KSh 2,000,000 monthly collection volume',
        '2,500 transactional SMS / month',
        'Split allocations, audit log & anomaly scanning',
        'eTIMS queue with OSCU/VSCU adapter readiness',
      ],
    },
    {
      name: 'Scale',
      badge: 'Enterprise',
      price: 'KSh 14,999',
      subtitle: 'Unlimited monthly volume for growing enterprises and finance teams.',
      featured: false,
      ctaLabel: 'Talk to us',
      ctaLink: '/early-access',
      features: [
        'Unlimited monthly collections volume',
        '5,000 transactional SMS / month',
        'Dedicated onboarding & custom ERP webhooks',
        'Full RBAC, 2FA, and priority support',
      ],
    },
  ];

  return (
    <div className="min-h-screen bg-[#080D18] text-slate-100 font-sans selection:bg-[#16A6D9] selection:text-slate-950 flex flex-col justify-between">
      <MarketingNavbar />

      <main className="max-w-7xl mx-auto px-6 py-20 w-full space-y-16">
        {/* Header */}
        <div className="space-y-4 max-w-3xl">
          <h1 className="text-5xl sm:text-6xl lg:text-7xl font-extrabold tracking-tight text-white leading-tight">
            Pricing that <span className="text-[#16A6D9]">grows with you.</span>
          </h1>
          <p className="text-lg text-slate-400">
            Start with a 14-day free trial (up to KSh 80,000 processed via Email alerts). Upgrade seamlessly as your monthly collections grow.
          </p>
        </div>

        {/* Pricing Cards */}
        <div className="grid grid-cols-1 md:grid-cols-2 lg:grid-cols-4 gap-6 items-stretch">
          {tiers.map((tier) => (
            <div
              key={tier.name}
              className={
                tier.featured
                  ? 'bg-[#16A6D9] text-slate-950 rounded-3xl p-7 flex flex-col justify-between space-y-8 min-h-[420px] shadow-2xl shadow-[#16A6D9]/10'
                  : 'bg-[#0B132B] border border-slate-800/80 rounded-3xl p-7 flex flex-col justify-between space-y-8 min-h-[420px]'
              }
            >
              <div className="space-y-4">
                <div
                  className={`text-xs font-bold uppercase tracking-wider ${
                    tier.featured ? 'text-slate-900/80' : 'text-slate-400'
                  }`}
                >
                  {tier.name} · {tier.badge}
                </div>
                <div className={`text-3xl sm:text-4xl font-extrabold ${tier.featured ? 'text-slate-950' : 'text-white'}`}>
                  {tier.price}{' '}
                  <span className={`text-sm font-medium ${tier.featured ? 'text-slate-900/70' : 'text-slate-400'}`}>
                    / mo
                  </span>
                </div>
                <p className={`text-xs leading-relaxed ${tier.featured ? 'text-slate-900 font-medium' : 'text-slate-300'}`}>
                  {tier.subtitle}
                </p>

                <ul className="space-y-2.5 pt-2 text-xs">
                  {tier.features.map((feat) => (
                    <li key={feat} className="flex items-start space-x-2">
                      <Check
                        className={`w-4 h-4 shrink-0 mt-0.5 ${
                          tier.featured ? 'text-slate-950' : 'text-[#16A6D9]'
                        }`}
                      />
                      <span className={tier.featured ? 'text-slate-950' : 'text-slate-300'}>{feat}</span>
                    </li>
                  ))}
                </ul>
              </div>

              <Link
                to={tier.ctaLink}
                className={
                  tier.featured
                    ? 'w-full py-3.5 px-4 rounded-xl bg-[#080D18] hover:bg-slate-900 text-white font-bold text-center text-sm transition shadow-lg'
                    : 'w-full py-3.5 px-4 rounded-xl border border-slate-700 hover:border-slate-500 text-white font-medium text-center text-sm transition'
                }
              >
                {tier.ctaLabel}
              </Link>
            </div>
          ))}
        </div>

        {/* Footnote Notice */}
        <div className="text-xs text-slate-500 pt-4">
          Free trial includes 14 days or KSh 80,000 processed volume with Email notifications. Direct settlement into your bank account via Tuma; zero funds custody. Not yet KRA-certified; eTIMS runs in manual review mode until accredited OSCU/VSCU credentials are connected.
        </div>
      </main>

      <footer className="py-8 px-6 bg-[#080D18] border-t border-slate-900 text-xs text-slate-500 text-center">
        Rodstar PayOps by Rodstar Tech Devs · rodstartechdevs.co.ke
      </footer>
    </div>
  );
};
