# Rodstar PayOps: Host Africa Production Deployment & Operations Guide

Rodstar PayOps runs natively on a single Python/FastAPI process paired with PostgreSQL — **no Redis, Celery, systemd worker daemons, n8n, or external paid workflow tools are required**. All background automations run durably inside PostgreSQL using `SELECT ... FOR UPDATE SKIP LOCKED`, atomic lease locks, and idempotency keys.

---

## 1. Runtime Architecture on Host Africa / cPanel / Passenger

| Component | Implementation | Purpose |
| :--- | :--- | :--- |
| **Web & API Server** | FastAPI + Uvicorn (single process, serves `backend/dist` SPA + `/api/v1/*`) | Handles user requests, webhooks (`POST /api/v1/webhooks/tuma/...`), and static React bundle |
| **Database** | PostgreSQL 15/16 (`DATABASE_URL` + `DATABASE_URL_SYNC`) | Tenant data, immutable GL ledger, billing, reports, outbound webhooks, and native `jobs` queue |
| **Scheduler (Primary)** | Host Africa / Linux Crontab calling `POST /internal/jobs/tick` | Drives all recurring schedules and retries deterministically every minute |
| **Scheduler (Fallback)** | In-process `APScheduler` (`SCHEDULER_ENABLED=true`) | Secondary safeguard if host cron temporarily stalls; database lease locks prevent overlap |
| **External Channels Only** | Tuma API (collections), HTTP SMS (`africastalking` / `generic_http`), SMTP Email, KRA eTIMS (Manual or OSCU/VSCU) | Outbound/inbound external adapters; zero funds custody, collections-only |

---

## 2. Database Migration & Initial Boot

Before starting the server or right inside `start.sh`:

```bash
cd backend
python3 -m alembic upgrade head
python3 -m alembic current
```

Confirm Alembic reports `0010_phase7_etims_reports_webhooks (head)` (or later head).

---

## 3. Required Environment Variables (`.env`)

Configure these in Host Africa environment settings or `backend/.env`:

```env
APP_NAME="Rodstar PayOps"
APP_ENV=production
DEBUG=false
DOMAIN=payops.rodstartechdevs.co.ke
FRONTEND_URL=https://payops.rodstartechdevs.co.ke

# Cryptography & Session Security (Generate unique strong values in production!)
SECRET_KEY=<64-char-hex-from-openssl-rand-hex-32>
CREDENTIALS_ENCRYPTION_KEY=<fernet-key-32-bytes-base64>
ACCESS_TOKEN_EXPIRE_MINUTES=30
REFRESH_TOKEN_EXPIRE_DAYS=7

# PostgreSQL (Required)
DATABASE_URL=postgresql+asyncpg://user:pass@host:5432/rodstar_payops?ssl=require
DATABASE_URL_SYNC=postgresql+psycopg2://user:pass@host:5432/rodstar_payops?sslmode=require

# Native PostgreSQL Queue & Host Cron Security
INTERNAL_CRON_SECRET=<64-char-hex-from-openssl-rand-hex-32>
INTERNAL_CRON_ALLOWED_IPS=127.0.0.1,::1
INTERNAL_CRON_RATE_LIMIT_PER_MIN=12
INTERNAL_CRON_MAX_SKEW_SECONDS=300
SCHEDULER_ENABLED=true
SCHEDULER_TICK_SECONDS=60
JOB_LEASE_SECONDS=300
JOB_BATCH_SIZE=20
AUTOMATION_DEFAULT_TIMEZONE=Africa/Nairobi

# SMTP Transactional Email (Brevo / cPanel / generic TLS)
SMTP_HOST=smtp-relay.brevo.com
SMTP_PORT=587
SMTP_USER=<smtp-user>
SMTP_PASSWORD=<smtp-password>
SMTP_TLS=true
EMAIL_FROM=enquiries@rodstartechdevs.co.ke
EMAIL_FROM_NAME="Rodstar PayOps"

# SMS Gateway (disabled | africastalking | generic_http)
SMS_PROVIDER=africastalking
SMS_API_KEY=<provider-api-key>
SMS_USERNAME=<at-username>
SMS_SENDER_ID=PAYOPS

# Tuma API Gateway (Collections-Only)
TUMA_BASE_URL=https://api.tuma.co.ke
TUMA_IS_SANDBOX=false
TUMA_API_KEY=<parent-api-key>
TUMA_BUSINESS_EMAIL=business@company.co.ke
TUMA_CALLBACK_URL=https://payops.rodstartechdevs.co.ke/api/v1/payments/tuma/callback
TUMA_WEBHOOK_SECRET=<tuma-hmac-secret>
TUMA_REQUIRE_WEBHOOK_SIGNATURE=true
TUMA_STATUS_LOOKUP_ENABLED=false

# KRA eTIMS Compliance (MANUAL | OSCU | VSCU)
ETIMS_ADAPTER_MODE=MANUAL
ETIMS_OSCU_BASE_URL=
ETIMS_VSCU_BASE_URL=
ETIMS_CMC_KEY=
ETIMS_DEVICE_SERIAL=
ETIMS_BH_ID=00
ETIMS_TIN=

# Outbound Tenant Webhooks
OUTBOUND_WEBHOOK_TIMEOUT_SECONDS=10
OUTBOUND_WEBHOOK_MAX_ATTEMPTS=5
```

---

## 4. Configuring Host Africa / cPanel Cron for `POST /internal/jobs/tick`

Add a **1-minute cron job** in your Host Africa cPanel Cron Jobs (or Linux `crontab -e`) to dispatch due schedules and queued background jobs (`reconciliation.run`, `tuma.poll_pending`, `billing.metering_check`, `billing.dunning_check`, `etims.submit_queue`, `reports.dispatch_scheduled`, `webhooks.retry_sweep`, `monitoring.anomaly_check`).

### Recommended: HMAC-SHA256 Signed Tick Script

Save as `/home/<cpanel_user>/payops_cron_tick.sh` (`chmod 700`):

```bash
#!/bin/sh
set -eu

DOMAIN="https://payops.rodstartechdevs.co.ke"
CRON_SECRET="${INTERNAL_CRON_SECRET:?Missing INTERNAL_CRON_SECRET}"
TS=$(date +%s)
BODY='{"batch_size":25}'
SIG=$(printf '%s.%s' "$TS" "$BODY" | openssl dgst -sha256 -hmac "$CRON_SECRET" -hex | awk '{print $NF}')

curl -fsS -X POST "${DOMAIN}/internal/jobs/tick" \
  -H "Content-Type: application/json" \
  -H "X-Cron-Timestamp: ${TS}" \
  -H "X-Cron-Signature: sha256=${SIG}" \
  -d "${BODY}" >/dev/null
```

Install the 1-minute crontab entry:

```cron
* * * * * INTERNAL_CRON_SECRET="<YOUR_SECRET>" /home/<cpanel_user>/payops_cron_tick.sh >> /home/<cpanel_user>/logs/payops_cron.log 2>&1
```

*(Alternatively, over private localhost/HTTPS you can pass `-H "X-Cron-Secret: ${INTERNAL_CRON_SECRET}"` directly.)*

---

## 5. Health Checks, Backups & Operations Verification

1. **Liveness / Readiness Probes:**
   ```bash
   curl -fsS https://payops.rodstartechdevs.co.ke/health/live
   curl -fsS https://payops.rodstartechdevs.co.ke/health/ready
   ```
2. **Database Backup Cron (Daily 02:00 EAT):**
   ```cron
   0 2 * * * pg_dump "$DATABASE_URL_SYNC" | gzip > /home/<cpanel_user>/backups/payops_$(date +\%F).sql.gz
   ```
3. **Database Restore Drill:**
   ```bash
   gunzip -c payops_2026-12-17.sql.gz | psql "$DATABASE_URL_SYNC"
   ```
4. **Operational Dashboards:**
   - **Automations & Health Alerts UI (`/automations`)**: Inspect queued/running/failed/dead jobs, toggle cron schedules, inspect anomalous payment bursts / amount spikes / webhook errors.
   - **Settings -> Plan & Billing & Webhooks (`/settings`)**: Monitor KSh 1,499/mo Starter usage metering, dunning state, Tuma provisioning auto-retries, and HMAC-signed outbound tenant webhook delivery logs.
   - **eTIMS Compliance (`/etims`) & Financial Reports (`/reports`)**: Queue issued invoices, record manual KRA portal references (zero fabricated control numbers), and export PDF/CSV reports.
