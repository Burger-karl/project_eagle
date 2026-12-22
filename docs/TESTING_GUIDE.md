# Testing Project Eagle

A step-by-step guide to testing Eagle locally, from the automated tests to a sandbox invoice and the System Integrator (SI) checks. Commands run from the project folder on Windows, with the virtual environment's Python. Each step says what you should see.

Everything here uses **sandbox** credentials only. A DigiTax sandbox key starts with `NGA_TEST`. Never test with a live key: a live submission creates a real NRS invoice.

## 1. Before you start

1. Copy `.env.example` to `.env` and fill in at least:
   - `SECRET_KEY` (any long random string)
   - `FIELD_ENCRYPTION_KEYS`: generate a key with
     `.venv/Scripts/python.exe -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`
     and keep a copy. If the key is lost, stored credentials cannot be decrypted.
   - `APP_PROVIDER=digitax`, `DIGITAX_API_KEY` (sandbox), `DIGITAX_ITEM_ID`, `FIRS_DIGITAX_PARTY_ID`
   - `SI_NAME`, and `SI_LICENCE_NUMBER` once NITDA issues it
   - `ALERT_EMAIL` if you want watchdog emails
2. Apply migrations: `.venv/Scripts/python.exe manage.py migrate`
3. Create a login for the dashboard: `.venv/Scripts/python.exe manage.py createsuperuser`

## 2. Automated tests (no network, no Redis, no SQL Server)

```
.venv/Scripts/python.exe -m pytest
```

Expected: everything passes, with a few tests skipped (the live sandbox tests).

`test_broker_check_is_quick_and_honest` measures time. It can fail when the PC is busy; run it again before treating it as a bug.

Only the SI compliance tests:

```
.venv/Scripts/python.exe -m pytest tests/test_compliance -v
```

## 3. Check the setup

```
.venv/Scripts/python.exe manage.py check
.venv/Scripts/python.exe manage.py digitax_sandbox check
.venv/Scripts/python.exe manage.py compliance_check --app-health
```

- `check`: "System check identified no issues".
- `digitax_sandbox check`: confirms the key is a sandbox key and DigiTax answers.
- `compliance_check`: lists open findings. On a fresh setup, `NO_SI_LICENCE` (until the licence number is set) is normal. No `APP_UNREACHABLE` or `APP_NOT_CONFIGURED`.

## 4. Start Eagle

In separate terminals:

```
.venv/Scripts/python.exe manage.py runserver
.venv/Scripts/celery.exe -A config worker --loglevel=info --pool=solo
.venv/Scripts/celery.exe -A config beat --loglevel=info
```

Redis must be running for Celery. Without Redis, uploads and retries from the dashboard still work: they run straight away instead of being queued.

Open http://127.0.0.1:8000/dashboard/ and sign in. The sidebar shows the SI name and licence ("not yet issued" until `SI_LICENCE_NUMBER` is set).

Optional sample data for a demo (never sent to NRS): `manage.py seed_demo_data`; remove it with `manage.py seed_demo_data --clear`.

## 5. Dry runs (nothing is sent)

```
.venv/Scripts/python.exe manage.py preview_excel path\to\invoices.xlsx
.venv/Scripts/python.exe manage.py digitax_sandbox excel path\to\invoices.xlsx
.venv/Scripts/python.exe manage.py preview_sage200
.venv/Scripts/python.exe manage.py digitax_sandbox sage200
```

Expected: each invoice is listed with its totals and the amount DigiTax would record. These must match. SI check failures print as `PROBLEM`, SI warnings as `WARNING`. Nothing is saved and nothing is written to Sage.

## 6. Send to the sandbox

### Excel upload (dashboard)

1. Dashboard, Excel page: download the template.
2. Fill one or two rows: invoice number, date, buyer, description, quantity, unit price, gross amount. Add a buyer TIN to make a B2B invoice; leave it blank for B2C.
3. Upload it.

Expected: each row ends as **CLEARED** with an IRN in the form `InvoiceNo-ServiceID-YYYYMMDD`. Within about 10 minutes the status sync adds the QR code.

### Sage 200 pull (dashboard)

1. Sage page: preview first, then pull a small batch.
2. Expected: invoices reach **CLEARED**.
3. Without Sage API credentials, invoices stay **CLEARED** and do not become WRITTEN_BACK: nothing was written to Sage. This is correct.

### Command line, with a tag so test numbers do not collide

```
.venv/Scripts/python.exe manage.py digitax_sandbox excel path\to\invoices.xlsx --submit --tag T1
```

## 7. Test the SI checks

### 7.1 An incomplete invoice is refused

Upload an Excel row with no description, or with a VAT rate of 5% on a standard-rated line.

Expected:
- the row is **FAILED** with a message starting "Not sent (SI checks)"
- nothing reached DigiTax
- `compliance_check` shows `FAILED_SI_CHECKS`

### 7.2 Every send is in the audit trail

```
.venv/Scripts/python.exe manage.py verify_audit
```

Expected: one `OK` line per client with the record count and the head hash. Write the head hash down: if a later run shows a smaller head, records were removed.

The records are also visible, read only, in Django admin under "System Integrator compliance". Admin cannot edit or delete them.

### 7.3 Tampering is detected

Do not tamper with records in a database you want to keep. A changed record fails verification permanently. The automated test shows it safely:

```
.venv/Scripts/python.exe -m pytest tests/test_compliance -k Tamper -v
```

Expected: four tests pass. They cover a changed field, a changed payload, a deleted record, and `verify_audit` exiting with an error.

### 7.4 Compliance report

```
.venv/Scripts/python.exe manage.py compliance_report --from 2026-12-01 --to 2026-12-31 --out report.csv
```

You can also open http://127.0.0.1:8000/api/compliance/report/ while signed in (add `?format=json` for JSON).

Expected:
- a header with the SI name, licence and each chain's head hash
- one row per send, with outcome `accepted`, `rejected` or `blocked`
- `audit_check` reads `ok` on every row

### 7.5 Status page and signing keys

- http://127.0.0.1:8000/api/compliance/status/ shows the active signing key, the audit chains and open findings.
- `manage.py si_keys list`: one ACTIVE key.
- `manage.py si_keys rotate`: a new ACTIVE key; the old one becomes RETIRED. Run `verify_audit` again: old records still verify.

### 7.6 Credentials are encrypted

1. Django admin, Client companies, open a client. Password and key fields are empty, with "stored, leave blank to keep".
2. Save without typing in them. The client still submits (repeat step 6).
3. After changing `FIELD_ENCRYPTION_KEYS` (new key first, old key kept), run `manage.py encrypt_credentials`. Only then remove the old key.

### 7.7 Watchdog alerts

1. Set `ALERT_EMAIL` (and the `EMAIL_*` settings).
2. Make a failure: upload a row that fails the SI checks.
3. Run `manage.py compliance_check --alert`.

Expected: one email listing the findings. The same findings are not emailed again for `SI_ALERT_REPEAT_MINUTES` (default 6 hours). With Celery beat running, the watchdog runs every 15 minutes on its own.

## 8. When something fails

| Symptom | Where to look |
|---|---|
| `COMPLIANCE_CHECK` | The message lists each missing or inconsistent field. Fix it at the source (Sage or Excel), then retry |
| `TOTAL_MISMATCH` | The lines do not add up the way DigiTax calculates them. Run the dry run in step 5 to see both totals |
| `PARTY_ERROR` | A B2B buyer has no email. Set `DIGITAX_PARTY_FALLBACK_EMAIL` |
| `APP_CONFIG` | A DigiTax item id or key is missing in `.env` |
| Stuck in SUBMITTING | The Celery worker is not running, or Redis is down |
| `verify_audit` FAILED | A record was changed outside Eagle. Treat it as a possible data breach (NITDA guideline s.12(iv)) |
