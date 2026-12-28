# Deploying the Eagle demo on Render (free plan)

The demo runs the dashboard, Excel uploads to the DigiTax **sandbox**, and the System Integrator features. It uses one free web service and one free Postgres database, both defined in `render.yaml`.

## What the free plan does not run

| Missing | Effect in the demo |
|---|---|
| Celery worker and beat (no free background workers) | Uploads and retries run inside the web request. Nothing happens on a schedule: no automatic retries, no QR status sync, no watchdog |
| Shell access | Setup runs at container start, driven by environment variables (below) |
| SMTP (ports 465 and 587 blocked) | No watchdog or alert emails |
| Access to your Sage SQL Server | No Sage pulls. Demo with Excel uploads and the sample data |
| Lasting storage | The free database expires 30 days after creation. Uploaded files disappear on restart |

The service sleeps after 15 minutes without traffic, and the first request then takes about a minute. Open the site shortly before a demo.

## Steps

1. Push this branch to GitHub.
2. In Render: **New > Blueprint**, then pick the repository. Render reads `render.yaml`.
3. Fill in the values it asks for:

   | Variable | Value |
   |---|---|
   | `FIELD_ENCRYPTION_KEYS` | A new Fernet key: `python -c "from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())"`. Keep a copy outside Render |
   | `DJANGO_SUPERUSER_USERNAME`, `_EMAIL`, `_PASSWORD` | Your dashboard login, created at first start |
   | `DIGITAX_API_KEY` | A **sandbox** key (starts `NGA_TEST`) |
   | `DIGITAX_ITEM_ID`, `FIRS_DIGITAX_PARTY_ID`, `DIGITAX_PARTY_FALLBACK_EMAIL` | The same values as your local `.env` |
   | `SI_LICENCE_NUMBER` | Blank until NITDA issues it |
   | `EAGLE_CLIENT_NAME`, `EAGLE_CLIENT_TIN`, `EAGLE_CLIENT_ADDRESS`, `EAGLE_CLIENT_EMAIL` | The supplier the demo invoices are issued for. Created once at first start, with no Sage connection |

   Already deployed the Blueprint before these were added? Add `DEMO_MODE=True` and the `EAGLE_CLIENT_*` variables under the service's **Environment** tab, then redeploy.

4. Deploy. The build installs packages and collects static files. Each start runs migrations, creates the login if it does not exist, adds sample invoices once (`EAGLE_SEED_DEMO=1`) and creates the client from `EAGLE_CLIENT_*` once.
5. Open `https://<service>.onrender.com/`. It redirects to the dashboard.
6. No client yet (the `EAGLE_CLIENT_*` values were left empty)? Add one in Django admin (`/admin/`) with the demo supplier's TIN and address. Leave its API key blank to use `DIGITAX_API_KEY`.
7. Upload an Excel file from the dashboard. Follow `docs/TESTING_GUIDE.md` from step 6.

`DEMO_MODE=True` (set in `render.yaml`) tells the dashboard there is no Sage server and no Redis here: the Pull button is hidden, the Sage pages say their data is sample data, and System health shows Sage and Redis as "Not used here" instead of errors.

## Installing Eagle as an app

The dashboard is a Progressive Web App. Render serves it over HTTPS, which installation needs.

- **Chrome or Edge (Windows, macOS, Android):** sign in, then click **Install app** in the dashboard's top bar, or the install icon in the address bar. Eagle opens in its own window with its own icon, and its shortcuts (Upload invoices, SI compliance) appear on the icon's menu.
- **iPhone or iPad (Safari):** Share, then **Add to Home Screen**.

Without a connection the app shows an offline page. It never stores invoice data or API responses on the device: only the app's own files (styles, scripts, fonts, icons) are cached.

## Before a presentation

1. Open the site 2 to 3 minutes early: the free service sleeps after 15 minutes idle and needs about a minute to wake.
2. Check **System health**: the APP card must say *Working*. If not, check `DIGITAX_API_KEY`.
3. Send one small Excel file (5 to 10 rows) as a rehearsal. Each row is a live sandbox call, so keep demo files small: the upload runs inside the request.
4. Do not send the same file twice: Eagle refuses a file it has already processed. Change an invoice number or use another file.
5. A good order to show: **Overview** (hero and how an invoice travels), **Excel intake** (upload, then click the file to see each row's IRN), **Overview** again (Live NRS transmissions), **SI compliance** (signed audit trail, verify, download the audit report), **System health**.

## Safety

`SANDBOX_ONLY=True` is set in `render.yaml`. With it on, Eagle refuses to send any invoice unless the APP is in sandbox (for DigiTax, a key starting `NGA_TEST`). The invoice fails with `COMPLIANCE_CHECK` and a message naming the reason. Keep it on for every demo deployment.

## Running the same image elsewhere

```
docker build -t eagle .
docker run -p 8000:8000 -e DJANGO_ENV=production -e SECRET_KEY=... -e FIELD_ENCRYPTION_KEYS=... \
  -e DATABASE_URL=postgres://... -e ALLOWED_HOSTS=localhost eagle
```

Add `--build-arg MSODBC=1` to include the Microsoft ODBC Driver 17 for SQL Server; `docker-compose.yml` does this, for Sage access. The same image runs Celery with `celery -A config worker` or `celery -A config beat` as the command.
