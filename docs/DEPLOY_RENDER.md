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

4. Deploy. The build installs packages and collects static files. Each start runs migrations, creates the login if it does not exist, and adds sample invoices once (`EAGLE_SEED_DEMO=1`).
5. Open `https://<service>.onrender.com/`. It redirects to the dashboard.
6. In Django admin (`/admin/`), add a client company with the demo supplier's TIN and address. Leave its API key blank to use `DIGITAX_API_KEY`.
7. Upload an Excel file from the dashboard. Follow `docs/TESTING_GUIDE.md` from step 6.

## Safety

`SANDBOX_ONLY=True` is set in `render.yaml`. With it on, Eagle refuses to send any invoice unless the APP is in sandbox (for DigiTax, a key starting `NGA_TEST`). The invoice fails with `COMPLIANCE_CHECK` and a message naming the reason. Keep it on for every demo deployment.

## Running the same image elsewhere

```
docker build -t eagle .
docker run -p 8000:8000 -e DJANGO_ENV=production -e SECRET_KEY=... -e FIELD_ENCRYPTION_KEYS=... \
  -e DATABASE_URL=postgres://... -e ALLOWED_HOSTS=localhost eagle
```

Add `--build-arg MSODBC=1` to include the Microsoft ODBC Driver 17 for SQL Server; `docker-compose.yml` does this, for Sage access. The same image runs Celery with `celery -A config worker` or `celery -A config beat` as the command.
