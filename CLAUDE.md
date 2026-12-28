# Project Eagle

Django + Celery middleware that sends Nigerian e-invoices to FIRS/NRS through an Access Point Provider (APP). Three intake paths: Sage 200 (ODBC), Sage 300 (ODBC) and Excel files (upload, watched folder, email).

## Commands

Windows venv; use its interpreter directly:

- Tests: `.venv/Scripts/python.exe -m pytest` (in-memory SQLite, `config.settings.test`; never needs Redis, SQL Server or network)
- Live DigiTax sandbox tests (opt-in, create sandbox invoices): `DIGITAX_SANDBOX_LIVE=1 .venv/Scripts/python.exe -m pytest -m integration tests/test_firs/test_digitax_sandbox.py`
- Sandbox end to end with real data: `manage.py digitax_sandbox check | sage200 | excel <file>`. Dry run unless `--submit`; saves nothing, never writes back to Sage. See the module docstring for options.
- Read-only previews: `manage.py preview_sage200`, `manage.py preview_excel <file>`
- The user tests through the dashboard (`runserver`, then the dashboard page): Sage pulls, Excel uploads and retries all go through the same pipelines.

## How an invoice flows

Every intake path ends in the same provider-neutral **mapped** dict (`Sage200FieldMapper`, `Sage300FieldMapper`, `ExcelFieldMapper`), handed to `get_provider(company).submit(mapped)` in `apps/firs/providers/`. Pipelines talk only to that interface; APP-specific payload rules live only in the adapter. `ClientCompany.app_provider` overrides the global `APP_PROVIDER`; `ClientCompany.firs_api_key` overrides the `.env` key.

Legacy, not on the pipeline path: `apps/firs/client.py` and root `firs_test.py`.

Amounts: every mapper ends in `apps/firs/amounts.finalise_amounts()` (5% VAT -> 7.5%, invoice discount, lines reconciled to the invoice net, VAT computed the NRS way). The DigiTax adapter refuses to send (`TOTAL_MISMATCH`) unless DigiTax's own arithmetic gives the invoice total to the kobo. Keep both sides on that one module. `invoice_schema.py` (UBL) is still used by the Interswitch adapter and the test double in `tests/fake_app.py`.

## DigiTax facts (checked against the sandbox's own /resources, 2026-11)

- Sandbox and live share `https://api.digitax.tech/ng/v1`; the key decides. Sandbox keys start `NGA_TEST`. Anything that submits for testing checks `DigiTaxProvider.is_sandbox_key` first.
- NRS invoice type codes differ from the internal UN/CEFACT `DocumentType`: NRS 381 = commercial invoice, 380 = credit note, 384 = debit note. Translate only in `DOCUMENT_TYPE_MAP`.
- VAT categories are `STANDARD_VAT` (rate fixed at 0.075), `ZERO_VAT`, `EXEMPTED`. A line's `tax_rate` must equal its category's rate.
- `POST /invoices` names the buyer only by `party_id`. B2B/B2G buyers are found or created by TIN at submit; B2C uses `FIRS_DIGITAX_PARTY_ID`.
- Dates are sent as today (NRS rejects back-dating); the source date goes in `notes`.
- DigiTax recomputes totals from quantity x unit price; a mismatch with the source total means NRS records a different amount.
- `apps/firs/providers/digitax_checks.py` encodes these rules; extend it when you learn a new one.

## Interswitch facts (official docs: docs.interswitchgroup.com/docs/nrs-e-invoicing, raw `.md` has exact JSON)

- SwitchTax API: `POST /Api/SwitchTax/Token` JSON `{ClientId, ClientSecret}` -> `Token`; `POST /Api/SwitchTax/postInvoice` with the full NRS invoice (we send every amount). The base URL is not public: it comes from Interswitch onboarding.
- We build the IRN: `InvoiceNo-ServiceId-YYYYMMDD` (invoice number stripped to letters/digits). Duplicate IRNs are rejected, so the same invoice number twice on one day collides; `--tag` makes test resends unique.
- One Interswitch client is an Aggregator for many taxpayers: credentials live in `.env`; per client only `nrs_business_id` / `nrs_service_id`. Taxpayers are registered once (`RegisterTaxpayerAggregator`).
- Sandbox vs live is per taxpayer (`MoveToProduction`, which deletes sandbox invoices). Never call it from code or tests.
- No status endpoint: an accepted invoice is final (stored TRANSMITTED). Credit/debit notes need `billing_reference` (original IRN).
- Sandbox runner shared by both APPs: `apps/firs/management/sandbox.py`; add an APP by subclassing `SandboxCommand`.

## Data gotchas

- Sage 200 `PostAR` rows with code `CBAR` (cash book) are customer receipts/refunds, not invoices; `SAGE200_EXCLUDED_TR_TYPES` keeps them out of every pull and retry. `manage.py cancel_sage_receipts` cleans up old ones.
- Sales-order documents keep un-invoiced lines; only `fQtyLastProcess*` amounts belong to the invoice. `InvNum.InvDisc` is an invoice-level discount %.
- Each DigiTax item has one tax category, and a line's rate must match its item's: zero-rated and exempt lines need their own items (`digitax_sandbox create-item`).
- Mapper VAT rates: test for `None`, since `rate or 7.5` turns a real 0% into 7.5%.

## Secrets and safety

`.env` holds real DigiTax and Sage credentials: read keys by name, show at most a prefix. The Sage databases are the client's books: read only. A sandbox IRN never goes back into Sage.

## System Integrator duties (apps/compliance)

NITDA's e-invoicing guideline (s.10-16, Appendix 1) defines what an SI must do; `docs/SI_COMPLIANCE.md` maps each duty to code.

- Every intake path submits through `apps.compliance.gateway.transmit(provider, mapped, client=, source=, source_ref=)`, never `provider.submit()` directly (the sandbox runner is the exception). It runs `checks.check_invoice()` (problems block with `COMPLIANCE_CHECK`), calls the APP, then appends a `TransmissionRecord`.
- `TransmissionRecord` rows form a hash chain per client and are signed with Eagle's ECDSA P-256 key (`signing.py`). Never update or delete them: `manage.py verify_audit` reports any change. Add a field to `audit._content()` only with a migration plan, since old records would stop verifying.
- Credentials on `ClientCompany`, `EmailIngestConfig` and `SigningKey` use `apps.core.fields.EncryptedTextField`. Do not filter on them. Production needs `FIELD_ENCRYPTION_KEYS`.
- Eagle does not make the NRS cryptographic stamp (IRN signing, CSID, QR): the APP does. Eagle checks it came back (`checks.stamp_warnings`, watchdog `MISSING_NRS_STAMP`).
- Commands: `si_keys list|rotate|revoke|public`, `verify_audit`, `compliance_report --out f.csv`, `compliance_check`, `encrypt_credentials`. API: `/api/compliance/status|report|keys/`.

## Deploying (Docker, Render)

- One image (`Dockerfile`, Debian bookworm) runs the web app via `deploy/start.sh` (migrate, optional superuser/demo seed from env, gunicorn). `--build-arg MSODBC=1` adds the SQL Server driver; without it only unixODBC is installed so `pyodbc` imports.
- `render.yaml` is the free-plan demo (web + Postgres, no Celery). `DATABASE_URL` overrides `DB_*`; production adds `RENDER_EXTERNAL_HOSTNAME` to `ALLOWED_HOSTS`, trusts `X-Forwarded-Proto`, serves static files with WhiteNoise. `/healthz/` needs no login or DB.
- `SANDBOX_ONLY=True` makes `gateway.transmit()` call `provider.ensure_sandbox()` and refuse otherwise. Keep it on for demos. See `docs/DEPLOY_RENDER.md`.
- `DEMO_MODE=True` (hosted demo): health reports Sage and Redis as `not_used`, the dashboard hides Sage pulls and labels Sage data as sample. `manage.py ensure_client` creates the client from `EAGLE_CLIENT_*` (run by `start.sh`).
- PWA: `apps/dashboard/pwa.py` serves `/manifest.webmanifest`, `/sw.js` (root scope) and `/offline/` from `templates/pwa/`. The worker never caches `/api/`, `/dashboard/api/` or `/admin/`. Icons in `static/dashboard/icons/` (PNGs rendered from the SVGs).
- Dashboard CSS is Tailwind, built from `apps/dashboard/frontend` (`npm run build`); rebuild after changing classes in the template or `dashboard.js`.
- `docs/CLIENT_ONBOARDING.md` is written for client companies; keep it in step with mapper and intake behaviour.
