# Integration API v1

Auth: `Authorization: Bearer ak_<tenant>.<secret>` (create under *Admin -> Integrations*; shown once). The token selects the tenant: it can only ever see that business's data. Errors: `{"error": "..."}` with 401 (bad token), 403 (missing scope), 404, 409 (duplicate `external_ref`), 422 (business rule).

| Method & path | Scope | Purpose |
|---|---|---|
| GET `/patients?phone=` or `?national_id=` | patients:read | Find patient |
| POST `/patients` | patients:write | Find-or-create by phone/national_id |
| GET `/lab/tests` | lab:read | Active catalog (code, name, price) |
| POST `/lab/orders` `{patient:{name,phone,national_id}, test_codes:[...]}` | lab:write | External clinic orders tests; patient matched or created |
| GET `/lab/orders/<number>` | lab:read | Status; results only after reviewer approval |
| POST `/prescriptions` `{external_ref, provider_name, patient:{...}, items:[{drug_name,dose,frequency,duration_days,quantity}]}` | prescriptions:write | Clinic sends Rx to pharmacy (idempotent on `external_ref`) |
| POST `/lab/orders/<number>/results` `{results:[{test_code, value}` or `{test_code, values:{"WBC":"7.2"}}]}` | lab:write | Instrument/middleware pushes **draft** results (component name or id); a reviewer still approves; sample must be received; repeat posts create new versions |
| GET `/prescriptions/<number>` | prescriptions:read | Dispensing status per item |
| GET `/providers/<id>/slots?date=YYYY-MM-DD` | appointments:read | Free slots |
| POST `/appointments` `{patient, provider_id, start_at:"YYYY-MM-DDTHH:MM"}` | appointments:write | Request booking (status `requested`) |
| GET `/fhir/Patient/<id>`, `/fhir/DiagnosticReport?patient=<id>` | fhir:read | FHIR-lite (lab values are `valueString`) |

Webhook events: `patient.created, appointment.created, appointment.updated, lab.order.created, lab.result.approved, prescription.created, pharmacy.sale.completed, invoice.paid`. Body `{id,event,created_at,data}`; header `X-Absher-Signature: sha256=<hmac of raw body with the subscription secret>`; at-least-once delivery (dedupe on `id`).

**Calendar feeds**: each provider can create a private iCalendar URL (*My profile -> Calendar*): `/calendar/<token>.ics` (`/o/<slug>/calendar/...` in multi-tenant mode). Shows first name only; regenerating the link revokes the old one.
**Onboarding import**: *Admin -> Import CSV* (patients, drugs with opening stock, lab tests) with dry-run preview and row-level errors.
