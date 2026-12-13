# Architecture

## Multi-tenancy (file-based)
One deployment can host many businesses. **Isolation is structural**: each tenant has its own directory, lock, backup, SQL export and API tokens.

```
DATA_DIR/
  _platform/            tenants registry, platform admins, platform audit
  tenants/<tenant_id>/  complete store for one business (all collections)
```
A request is bound to one tenant by (1) the URL slug `/o/<slug>/...` (public pages, login), (2) the login session (`tid`), or (3) the API token (`ak_<tenant_id>.<secret>`). Services only ever receive that tenant's `Store`, so there is no cross-tenant query to get wrong. With a single tenant, URLs stay clean (`/login`, `/providers`).
- **Platform console** `/platform` (separate login, MFA, throttling): create/suspend tenants, set modules (`lab,clinic,pharmacy`), plan, max users; reset a tenant admin; platform backup.
- **Tenant admin** manages their own users/approvals/modules (within what the platform allows).
- Existing single-business installs are adopted automatically as tenant `default` on first start.
- Moving to a database later: one schema (or `tenant_id` column) per tenant from `flask data export-sql --tenant <slug>`; the `Store` interface (`read`/`update`) is the only thing to replace.

## Three systems, one platform
`ENABLED_MODULES` (or *Admin -> Organization*) turns modules on per deployment:

| Deployment | Modules | Typical pilot |
|---|---|---|
| Lab | `lab` | Existing independent lab |
| Clinic | `clinic` | Existing clinic (orders labs / prescribes externally via API) |
| Pharmacy | `pharmacy` | Existing pharmacy (receives prescriptions via API) |
| 360 | all three | One group running all three; lab orders and prescriptions flow in-process |

Shared core: patients + medical profile + vitals, appointments, invoices/payments, users/roles, provider profiles, attendance/payroll, audit log, API tokens, webhooks.

```
app/
  core/      schema.py (data model)  store.py (file store)  sqlexport.py (integrity + SQL)
             access.py (roles/permissions/modules)  common.py  events.py (outbox)
  services/  lab, clinic, pharmacy, accounts, appointments, medical, billing, integrations, attendance
  web/       portal (cross-module), clinic, pharmacy blueprints;   routes.py = lab + auth;   api.py = /api/v1
```
Business rules live in `services/` and run inside one `store.update(fn)` transaction, so a failed rule changes nothing (e.g. a multi-line pharmacy sale that runs out of stock halfway deducts nothing).

## Data on disk (database-ready)
`DATA_DIR/<collection>.json` = `{"collection","schema_version","records":[...]}` plus `_meta.json`.
`app/core/schema.py` declares for every collection: typed columns, primary key, unique sets, foreign keys and child tables (`orders.test_items -> order_items`, `invoices.lines`, `prescriptions.items`, `sales.lines`). Undeclared fields survive in an `extra` column.

```
flask --app run.py data check                 # required / unique / foreign-key validation
flask --app run.py data export-sql -o db.sql  # DDL + INSERTs, loads in SQLite as-is (tested with FKs on)
flask --app run.py data backup / restore
```
**Move to PostgreSQL** = load `db.sql` (swap INTEGER booleans for BOOLEAN, JSON TEXT for JSONB), then replace `Store` with a class exposing the same `read()` / `update(fn)` (or port services to a repository layer). Keys are UUID strings, timestamps ISO-8601 - no re-keying required.

## Access model
Permissions per role in `access.py`; routes use `permission_required(..., module=...)`. Roles: admin, receptionist, technician, reviewer, lab_specialist, doctor, nurse, pharmacist, pharmacy_assistant.

**Provider self-service**: a doctor/pharmacist/lab specialist/nurse registers at `/signup` with the organization invite code -> account `pending` -> admin approves -> provider edits own profile (specialty, fee, weekly hours, bio) -> admin verifies license -> provider may publish to the public directory (`/providers`), where patients request bookings. Changing the license number voids verification.

## Integration model
- REST `/api/v1` with scoped bearer tokens (SHA-256 hashed at rest, shown once). See `docs/API.md`.
- Outbound webhooks via a transactional outbox (`webhook_events`), HMAC-SHA256 signed, https-only, private/loopback destinations refused; delivery by `flask data deliver-webhooks` on a scheduler.
- FHIR-lite `Patient` and `DiagnosticReport` read endpoints.

## Known limits (be aware before pilots)
- Multi-tenancy is file-based: one process, one worker, all tenants share the machine (noisy-neighbour risk, no per-tenant resource limits besides `max_users`). Fine for tens of small tenants; move to SQL for scale.
- The platform operator can technically read all tenant files on disk; encrypt the volume and restrict server access. Tenant secrets (SMS credentials) are encrypted with a key derived from `SECRET_KEY` - **losing or rotating `SECRET_KEY` makes them unreadable** (re-enter them) and invalidates sessions.
- Whole store of a tenant is read per request: fine for pilot volumes, not for production scale.
- Allergy screening is name + starter drug-class matching (`drug_classes.py`); no interaction database.
- Lab flags only when the range text is parseable (see `services/ranges.py`).
- Reminders/webhooks/backups need a scheduler (see `docs/OPERATIONS.md`).
- No patient login portal, insurance claims, e-invoicing/drug-authority integrations or analyzer-native (HL7/ASTM) interfaces (a JSON results API exists for middleware).
- Verified by automated tests (144), a whole-site crawl as every role, and a real-Chrome walkthrough, but not an external security audit.
