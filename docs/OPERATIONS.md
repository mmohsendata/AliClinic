# Operations & security runbook

## Deploy
- **Docker**: `docker build -t absher . && docker run -p 8000:8000 -v absher-data:/var/data -e SECRET_KEY=... -e BOOTSTRAP_ADMIN_USERNAME=admin -e BOOTSTRAP_ADMIN_PASSWORD=<16+ chars> -e ENABLED_MODULES=lab absher`
- **Render**: `render.yaml` (persistent disk at `/var/data`). Always HTTPS (`COOKIE_SECURE=true`).
- Single gunicorn worker by design (file store + lock). Health: `/health` (process), `/ready` (store readable).
- Env: `SECRET_KEY` (persistent, random - also encrypts stored SMS credentials), `DATA_DIR`, `ENABLED_MODULES`/`ORG_NAME` (only for the first/default tenant), `PLATFORM_ADMIN_*`, `BACKUP_*`. Notification providers are configured per tenant in *Messages & reminders* (Twilio SMS/WhatsApp or any https gateway).

## Multi-tenant operations
- Bootstrap the operator: set `PLATFORM_ADMIN_USERNAME` / `PLATFORM_ADMIN_PASSWORD` (14+ chars) once, or `flask --app run.py platform create-admin`. Sign in at `/platform/login`, change the password, **enable MFA** (Security).
- Provision a customer: console form or `flask --app run.py platform create-tenant --name "..." --slug alnoor --modules lab --admin-username owner` -> prints the one-time admin password. The customer signs in at `/o/<slug>/login` (or `/login` + organization code).
- Suspend (unpaid/abuse): console -> *Suspend*; UI, public pages and API tokens of that tenant stop immediately, data is kept.
- Per-tenant CLI needs `--tenant <slug>` once more than one tenant exists (`data check`, `data export-sql`, `seed-*`, `create-admin`). Jobs below iterate over all active tenants.
- Offboarding/portability: `data export-sql --tenant <slug>` + `data backup --tenant <slug>`; deleting a tenant is deliberately manual (remove `tenants/<id>/` after you are sure).

## Backup options
| Option | How |
|---|---|
| Download from the UI (tenant admin) | *Data & backup* page; give a passphrase (12+) to get an AES-256-GCM encrypted `.zip.enc` |
| Platform download | Platform console -> Backup (all tenants + registry) |
| Scheduled to a local folder (second disk / USB / NAS mount) | `BACKUP_DIR=/mnt/backup` (default `<DATA_DIR>/_backups`), `BACKUP_PASSPHRASE=...`, `BACKUP_KEEP=14`, then cron `flask --app run.py data backup-run`, or set `AUTO_BACKUP_HOURS=24` for an in-process timer (no cron needed) |
| Save on server disk from the UI | *Data & backup* page -> "save backup now" (tenant admin) or Platform console (all tenants); lists, downloads and verifies saved files |
| Verify | `data backup-verify <file> [--passphrase ...]` checks checksums, JSON and foreign-key integrity without touching live data - schedule it against the latest separate-disk copy |
| Restore | `data restore <file> --yes [--tenant slug]`; verification runs first, current files are moved to `_restore_backups/<timestamp>/` |
One archive per tenant plus one platform archive is written per run; retention keeps the newest `BACKUP_KEEP` of each series. **Store the passphrase separately from the backups** - without it they cannot be opened. Backups are local-disk only (no cloud upload). Keep `BACKUP_DIR` on a different physical disk from `DATA_DIR`, and copy it periodically to another machine/USB.

## Scheduled jobs (cron / Render cron)
| Every | Command |
|---|---|
| 1 min | `flask --app run.py data deliver-webhooks` |
| 15 min | `flask --app run.py data send-reminders` (queues appointment reminders for the next 24h and sends via each tenant's connector) |
| daily | `flask --app run.py data backup-run` (see Backup options) |
| weekly | `data backup-verify` on the newest backup copy, and a restore drill into a scratch instance |
Restore: `flask --app run.py data restore <zip> --yes` (current files are moved aside, not deleted). Test a restore before go-live.

## Security controls now in place
CSRF; hashed passwords (12+ chars); first-login password change; **login throttling** (5 failures/15 min per user+IP, 30 per IP); **TOTP two-factor** (RFC 6238, replay-protected, enrol at *Account security*); **session revocation** on password change/reset/deactivation and on demand; admin password reset with one-time temporary password; user deactivation (last admin protected); strict security headers + CSP + `no-store` on pages; signed/hashed API tokens; https-only, public-address-only webhooks; honeypot + rate limits on public forms; patient-record **view audit** and export audit (`/admin/audit`); CSV formula-injection guard; patient result links are random, expiring, identity-checked, rate-limited and revocable.

## Before real patient data (not code - do these)
1. Independent penetration test / security review; enable MFA for every admin.
2. Written privacy policy, data-processing terms and retention policy; confirm Egyptian/GCC health-data and personal-data law requirements (e.g. Egypt's Personal Data Protection Law) with counsel - this software does not make you compliant by itself.
3. Clinical sign-off: lab reference ranges, the drug-class allergy list (`app/services/drug_classes.py` is a *starter*), and pharmacy return policy (restock is off by default).
4. Confirm tax-invoice / e-receipt and drug-authority obligations for your country; they are **not** integrated.
5. Backup + restore drill; uptime monitoring on `/ready`.

## Startup data
New tenants can load a starter catalogue so they are not empty:

| How | Command / place |
|---|---|
| Admin UI | *Data & backup* page -> "تحميل البيانات الأولية" (lab and/or pharmacy; only modules enabled for the tenant) |
| CLI | `flask --app run.py data seed-startup [--tenant slug] [--modules lab,pharmacy] [--approve-lab]` |
| At provisioning | `flask --app run.py platform create-tenant ... --seed` |

Content (`app/services/startup_data.py`): ~78 lab tests with adult reference ranges + 24 lab supplies, ~113 generic medicines (Rx / controlled flags, no stock), ~33 specialties for sign-up suggestions.
Rules: safe to re-run (never overwrites edits); prices are 0; lab tests are **not approved** until the lab director reviews them in the catalogue (or `--approve-lab` records the reviewer); edit the lists in the module to match local practice. The data is generic starter content, not a licensed drug/lab database.

## Patient portal operations

**Alerts to patients.** Booking, confirmation/cancellation, lab results ready (never the values), pharmacy request updates,
new messages and payment receipts create an in-app alert for every patient with a portal login. SMS/WhatsApp are queued when the
business configured a connector, e-mail when `SMTP_HOST` is set and the patient has an address; patients can opt out of both in
*My profile*. Delivery happens when you run `flask --app run.py data send-reminders` (also queues 24h appointment reminders) -
schedule it every few minutes (cron / Task Scheduler).

**Online payments** (`PAYMENTS_MODE`):
* `off` (default) - no pay button; patients settle at the front desk.
* `sandbox` - built-in simulated checkout. **No real money moves**; use for demos and tests only.
* `hosted` - the patient is redirected to `PAYMENTS_CHECKOUT_URL?session=<id>&amount=<n>&return=<url>`. Your provider (or a small
  bridge in front of Stripe/Paymob/etc.) must call `POST /api/v1/payments/webhook` with JSON
  `{"tenant":"<slug>","session_id":"...","status":"paid|failed|cancelled","amount":123.45,"reference":"..."}` and header
  `X-Signature: hex(HMAC_SHA256(PAYMENTS_WEBHOOK_SECRET, raw body))`. The call is idempotent; an amount mismatch, or a payment
  for an invoice already settled elsewhere, marks the session `needs_review` (Records > payment sessions) for a manual refund.
  This application never sees card data. No provider is bundled: connecting a real gateway needs your merchant account.

**Messaging.** Patients message the front desk or a published doctor; doctors/nurses see their own threads, reception and admins the
desk. Text only, 2000 characters, rate limited; it is not an emergency channel (the screens say so).

**Patient data export.** *My profile > Download my data* gives the patient one JSON file of everything held about them.

## Settings page (Admin > الإعدادات والهوية, `/admin/settings`)

Everything below is per business (tenant), saved in `site_settings`, audited, and needs no restart or file edits:

* **Identity & colours** - site name, tagline, logo (PNG/JPG/WEBP/GIF/SVG up to 150 KB, stored inside the tenant data), contact details, currency symbol,
  primary/accent colours (picker, presets, live preview), light/dark/auto scheme, font size, corner style, lab-report header/footer text.
  Applied to the dashboard, login page, patient portal and printed lab reports (reports always stay light).
* **Portal & sign-up** - switch patient self-sign-up, provider self-sign-up and the public provider directory on/off; login welcome text.
* **Online payments** - mode, hosted checkout URL and webhook secret (encrypted). Blank mode = fall back to `PAYMENTS_*` environment variables.
  The webhook is verified with the **business's** secret (looked up from the `tenant` field in the payload).
* **E-mail (SMTP)** - host/port/user/password (encrypted)/from/STARTTLS and a "send test e-mail" button. Blank host = `SMTP_*` environment variables.
* **SMS / WhatsApp** - existing connectors page, linked from the same tabs. Business info and backups are one click away too.
