# Assessment of the original code (commit fe7b785)

Scope reviewed: Flask app, single JSON store, lab workflow, inventory, attendance, 25 tests (all passing).

## What was good (kept)
- **Lab workflow is thoughtfully modelled**: order -> sample timeline -> result versions -> reviewer approval, with locked approved results, reason-required edits, rejected-sample handling, per-test result templates, and a recipe snapshot on each order so later catalog edits do not rewrite history.
- **Honest clinical posture**: reference ranges are not asserted as local standards; templates must be reviewed and verified by the lab.
- **Sound security basics**: CSRF on all forms, hashed passwords, forced first-login password change, HttpOnly/SameSite cookies, server-side role checks, atomic file writes with a lock, bootstrap admin from env.
- **Good test discipline** for the lab path, including concurrency/lock behaviour.

## Problems found
| # | Finding | Impact | Status |
|---|---------|--------|--------|
| 1 | Lab-only product; "patients" are lab patients with no medical profile, appointments, encounters, prescriptions or drugs | Cannot serve clinics/pharmacies | Added clinic + pharmacy modules |
| 2 | One JSON file holding every collection, re-parsed on every `read()` (several per request, including the template context processor) and fully rewritten on every change | Slow growth path, wide blast radius for corruption, not DB-shaped | Replaced by one file per collection, only changed files rewritten, schema registry |
| 3 | No declared schema; foreign keys implied (`patient_id`, `test_id`) and never checked; orders embed denormalised names | Hard to migrate to SQL, silent dangling references | `app/core/schema.py` + integrity checker + SQL exporter |
| 4 | Roles hard-coded as tuples in each decorator; admin-only user creation | No path to per-provider profiles or new roles | Permission matrix (`app/core/access.py`) |
| 5 | `paid` on orders was always 0 and no invoices/payments existed | Revenue KPI meaningless | Shared invoices/payments, order `paid` kept in sync |
| 6 | `routes.py` 745 lines mixing CLI, auth, lab, attendance | Hard to extend | New modules are separate blueprints; lab routes left functionally intact |
| 7 | No login throttling/lockout, no password reset, no MFA, sessions not revoked on password change | Credential-guessing risk | **Not fixed** - see roadmap |
| 8 | No backup/restore or data export from the app | Operational risk (README said so) | `flask data backup/restore`, admin download |
| 9 | Deploy config assumed a single store file | Needed a migration path | Legacy `store.json` auto-imported on first start |

## Not changed on purpose
Lab business logic, attendance/payroll logic and the Arabic UI conventions were left alone except for: shared helpers moved to `app/core/common.py`, `create_order` now creates an invoice and accepts an encounter link, and emits integration events.
