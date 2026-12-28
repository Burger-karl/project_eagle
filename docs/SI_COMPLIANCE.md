# Project Eagle and the System Integrator duties

How Project Eagle meets each System Integrator (SI) duty in NITDA's *National Regulatory Guideline for Electronic Invoicing in Nigeria 2025* (updated March 2026). Section numbers refer to that guideline. "Appendix 1" is its Operator Guidelines for System Integrators.

Status key: **Done** = implemented and tested. **APP** = the Access Point Provider (DigiTax, Interswitch) performs it; Eagle checks the result. **Not code** = an organisational step that software cannot complete.

## Integration duties (Appendix 1 b)

| Duty | Status | Where |
|---|---|---|
| 1. ERP compatibility | Done | Sage 200 and Sage 300 over ODBC (read only); Excel through upload, a watched folder and email |
| 2. Data mapping to the national schema | Done | `Sage200FieldMapper`, `Sage300FieldMapper`, `ExcelFieldMapper`; amounts through `apps/firs/amounts.py` |
| 3. Secure transmission through a licensed APP | Done | `apps/firs/providers/` (HTTPS only). Interswitch uses a bearer token; DigiTax uses an API key |
| 4. Troubleshooting and monitoring | Done | Dashboard. The `compliance_watchdog` task runs every 15 minutes and emails `ALERT_EMAIL` |

## Legal and technical standards (Appendix 1 c)

| Duty | Status | Where |
|---|---|---|
| 1. Invoices transmitted and stored securely, with protection against tampering | Done | Signed, hash-chained `TransmissionRecord` (`apps/compliance/audit.py`). `manage.py verify_audit` finds edited, deleted or inserted records |
| 2. Digital signature, CSID, ECDSA | APP + Done | NRS signs the invoice and issues the CSID/QR through the APP. Eagle signs its own record of each transmission with ECDSA P-256 / SHA-256, and warns when the NRS stamp is missing (`checks.stamp_warnings`, watchdog `MISSING_NRS_STAMP`) |
| 3. XAdES / PAdES | Not applicable | Eagle sends JSON to the APP. It produces no XML or PDF invoice to sign |
| 4. OAuth 2.0; client id and secret stored securely | APP + Done | The APP chooses its auth scheme. Every stored credential is encrypted at rest (`EncryptedTextField`, Fernet). Production refuses to start without `FIELD_ENCRYPTION_KEYS`. Admin screens never show stored secrets |
| 5. Data validation: mandatory fields, VAT arithmetic, structure | Done | `apps/compliance/checks.py` runs before every transmission. Problems stop the invoice with `COMPLIANCE_CHECK`; warnings are recorded |

## Cryptographic security (Appendix 1 d)

| Duty | Status | Where |
|---|---|---|
| 1. Each invoice validated and stamped | APP + Done | The APP or NRS validates and stamps; Eagle validates first (c5) and checks the stamp came back |
| 2. Key generation (FIPS 186), private key kept secure, no export | Done | `apps/compliance/signing.py`: P-256 keys, private key encrypted at rest, no export command. An HSM is not used; the guideline allows "another secure method" |
| 3. Digital certificate issuance and renewal (OTP, CSR) on the NRS platform | APP / portal | The taxpayer creates keys and registers the device in the NRS e-invoicing portal, or the APP does it. No NRS API for this is available to Eagle |
| 4. Certificate revocation, CRL/OCSP | Partly | Eagle's own keys: `manage.py si_keys revoke <kid> --reason ...` (records signed afterwards fail verification). NRS certificates: managed in the NRS portal |

## Error handling (Appendix 1 e)

| Duty | Status | Where |
|---|---|---|
| 1. Validation errors identified, corrected, resubmitted | Done | Error codes and messages kept per invoice. Retries back off exponentially, and the dashboard has a retry action. Watchdog codes `FAILED_SI_CHECKS` and `RETRIES_EXHAUSTED` |
| 2. Invoices stored during downtime, sent later | Done | Every invoice is saved in Eagle's database before sending; Celery retries it |
| 3. Real-time support and health monitoring | Done | Watchdog (stuck submissions, APP unreachable, audit integrity, key age) and `/api/compliance/status/` |

## Compliance monitoring and reporting (Appendix 1 f)

| Duty | Status | Where |
|---|---|---|
| i. Monitor compliance | Done | Pre-submission checks and the watchdog |
| ii. Audit logs and reports | Done | `TransmissionRecord` covers every intake path, including Excel, which had no log before. Reports: `manage.py compliance_report --from --to --out` and `/api/compliance/report/` (CSV or JSON), with each chain's head hash |
| iii. System updates for rule changes | Done | NRS rules live in `checks.py`, `amounts.py` and the adapter check modules |

## Licensing conditions (s.10 to s.16)

| Condition | Status |
|---|---|
| NITDA accreditation, application fee, ₦10M paid-up capital, ⅓ Nigerian ownership, director experience | Not code |
| Software tested and approved by a licensed Software Quality Assurance firm (s.10(ii)) | Not code. The test suite and this document support that review |
| Licence number on every product (s.12(ii)) | Done once issued: set `SI_LICENCE_NUMBER`. It appears on the dashboard, in reports and on every audit record |
| Nigeria Data Protection Act 2023 compliance (s.11(vii)) | Partly. Credentials are encrypted and access needs a login. A DPA assessment, privacy policy and retention policy are organisational work |
| Operations manual, dispute resolution, whistle-blowing policy (s.11(vi)) | Not code |
| Data breach reporting (s.12(iv)) | Not code. The watchdog's `AUDIT_TAMPERED` alert is one detection source |

## Operating it

```
python manage.py migrate                     # encrypts stored credentials, creates the audit tables
python manage.py si_keys rotate              # first signing key (made automatically on first send otherwise)
python manage.py compliance_check --app-health
python manage.py verify_audit                # keep the printed head hashes outside Eagle
python manage.py compliance_report --from 2026-12-01 --to 2026-12-31 --out dec.csv
```

Production `.env` needs `SECRET_KEY`, `FIELD_ENCRYPTION_KEYS`, `ALERT_EMAIL` and, once issued, `SI_LICENCE_NUMBER`.
