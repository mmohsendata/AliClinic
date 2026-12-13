# Market comparison

Sources: vendor-authored roundups retrieved Dec 2026 (listed at the end). They are marketing material; **prices and rankings below are indicative and must be confirmed with vendors**. "Absher" = this system as implemented now. Ratings: ● solid, ◐ basic/partial, ○ absent.

## 1. Lab (vs LIS: LigoLab, Clinisys Harvest, CGM LabDAQ, Dendi, LIMS IQ, Apex LIS)
| Capability | Typical LIS | Absher |
|---|---|---|
| Order -> sample -> result -> approval, audit trail | ● | ● |
| Result templates + reference ranges | ● | ◐ (templates; **sex-specific ranges, H/L and critical flags** from range text; no age-banded ranges, no delta checks) |
| Analyzer/instrument interfaces (HL7/ASTM) | ● | ○ |
| EHR/HL7/FHIR interfaces | ● | ◐ (REST + FHIR-lite DiagnosticReport) |
| QC (Levey-Jennings, Westgard), accreditation tooling | ● | ○ |
| Billing / RCM / insurance | ● (LigoLab: native LIS+RCM) | ◐ (invoices, payments; no claims) |
| Reagent inventory | ◐-● | ● (per-test consumption recipes, auto-deduct) |
| Barcode labels, outreach/courier tracking | ● | ◐ (**patient result links with identity check**; no labels/courier) |
| Arabic RTL UI, small-lab pricing | ○ | ● |
| Price (as reported) | ~$500-$2,200+/month, many quote-only | self-hosted |

## 2. Clinic (vs EMR/PM: athenahealth, Tebra, DrChrono, Elation, CharmHealth, Practice Fusion; Egypt/GCC: Vezeeta (booking marketplace + doctor app), TabeebHub, TabeebPlus, Clinit)
| Capability | Typical EMR | Absher |
|---|---|---|
| Scheduling, no double-booking, public booking page | ● | ● (slots from provider hours; public requests need staff confirmation) |
| SOAP notes, vitals, diagnoses | ● | ● (free-text diagnoses; no ICD-10 coding/search) |
| Medical profile, allergies, chronic conditions | ● | ● |
| e-Prescribing | ● (Surescripts etc. in US) | ◐ (internal Rx -> in-house pharmacy or REST to external one; no national e-Rx network) |
| Lab ordering + results in chart | ● | ● in-house / ◐ external via API |
| Patient portal, telehealth, reminders (SMS/WhatsApp) | ● | ◐ (**reminder outbox + gateway sender**, result links; no patient login portal, no telehealth) |
| Insurance claims | ● | ○ |
| Multi-doctor + provider self-service profile | ● | ● (invite code, approval, license verification, directory) |
| Marketplace demand generation | Vezeeta | ○ (own directory only) |
| Arabic-first | TabeebHub/Clinit ● | ● |
| Price (as reported) | ~$25-$399/provider/month; athena = % of collections | self-hosted |

## 3. Pharmacy (vs BestRx, PioneerRx, Rx30, ComputerRx)
| Capability | Typical PMS | Absher |
|---|---|---|
| Batch + expiry tracking, FEFO, near-expiry alerts | ◐-● (verify in demos) | ● |
| Rx queue, partial dispensing, remaining quantity | ● | ● |
| POS (barcode), stock ledger, write-offs, **returns/credit notes** | ● | ● |
| Controlled-drug handling | ● (registers, e-Rx) | ◐ (pharmacist-only, Rx required, never restocked on return; no controlled register report) |
| Drug interaction / dosing checks | ● (licensed DB) | ◐ (**allergy by drug class + cross-reactivity**, starter list; no interaction/dosing DB) |
| Insurance adjudication, wholesaler EDI | ● | ○ |
| Supplier/purchasing | ● | ● (**purchase orders with partial receiving**; no EDI) |

## 4. 360 / ERP angle
Odoo, OpenMRS/Bahmni, OpenEMR, Medplum and GNU Health are the realistic open-source comparators; typical commercial hospital suites (Epic, Oracle Health) are out of scope for this size. Absher's differentiator is **one small, Arabic-first codebase where clinic -> lab -> pharmacy share one patient record**, with file storage now and a tested SQL path. Its gap is depth: it is a credible pilot platform, not yet a replacement for mature products in claims, interfaces, QC, clinical decision support or compliance.

## 5. Added in the hardening release (vs the gap list)
Login throttling, TOTP MFA, session revocation, admin password reset/deactivation, security headers, rate-limited public forms, view/export audit trail, management reports + CSV export, reminder outbox, secure patient result links, sex-specific/critical lab flags, drug-class allergy screening, purchase orders, returns, barcode POS, Docker + CI, `/ready`.

## 5b. Added in the multi-tenant release
Structural multi-tenancy (per-tenant data directory), platform console with MFA, suspension/plans/module and user quotas, tenant-bound API tokens, encrypted backups with verification, scheduled backups to folder or S3-compatible storage with retention, Twilio SMS/WhatsApp and generic gateway connectors with encrypted credentials, private calendar feeds, instrument results API, CSV onboarding import.

## 6. Remaining gaps, ranked for productization
1. **PostgreSQL** for scale and per-tenant resource isolation (multi-tenancy itself now works on files).
2. Independent security review, encrypted backups on a separate disk, legal/privacy work (see `docs/OPERATIONS.md`).
3. Country integrations: tax e-invoicing, drug-authority databases, insurers, national health records - confirm requirements with the authorities.
4. Patient login portal and telehealth; native WhatsApp provider adapters.
5. Lab: age-banded ranges, delta checks, QC (Westgard), analyzer interfaces (HL7/ASTM), sample labels.
6. Clinical decision support: licensed interaction/dosing database, ICD-10 coding.
7. Insurance claims; controlled-drug register report; purchasing EDI; multi-branch.

## Sources
- [LigoLab: Best LIS Systems 2026](https://www.ligolab.com/industry-insights/best-lis-systems-in-2026-top-laboratory-information-systems-compared-for-clinical-pathology-and-outreach-labs)
- [LIMS IQ: Best Cloud LIS for Small Labs](https://limsiq.com/best-cloud-lis-small-labs/)
- [Capterra: LIMS for small businesses](https://www.capterra.com/laboratory-information-management-system-software/s/small-businesses/)
- [Freed: 11 Best EMR Tools 2026](https://www.getfreed.ai/resources/best-emr-tools-for-small-practices)
- [DeepCura: Best EMR for Small Practices](https://www.deepcura.com/resources/best-emr-for-small-practices)
- [Guideflow: pharmacy inventory software](https://www.guideflow.com/blog/pharmacy-inventory-management-software)
- [IntuitionLabs: Pharmacy management systems](https://intuitionlabs.ai/articles/pharmacy-management-systems-guide)
- [TabeebHub](https://tabeeb-hub.com/en), [TabeebPlus](https://tabeebplus.com/en), [Clinit](https://clinit.app/compare/vezeeta), [Vezeeta](https://www.vezeeta.com/en/generic/aboutus)
