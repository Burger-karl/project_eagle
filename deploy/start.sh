#!/bin/sh
# Start the Eagle web app in a container (Render, docker run).
#
# Render's free plan has no shell, so the one-time setup runs here, guarded by env vars:
#   DJANGO_SUPERUSER_USERNAME / _EMAIL / _PASSWORD   create the dashboard login (skipped if it exists)
#   EAGLE_SEED_DEMO=1                                 add sample invoices (never sent to NRS; skipped if present)
#   EAGLE_CLIENT_TIN (+ _NAME, _ADDRESS, _EMAIL)      create the client invoices are sent for (once)
set -e

python manage.py migrate --noinput

if [ -n "$DJANGO_SUPERUSER_USERNAME" ] && [ -n "$DJANGO_SUPERUSER_PASSWORD" ]; then
    python manage.py createsuperuser --noinput 2>/dev/null \
        && echo "Created superuser $DJANGO_SUPERUSER_USERNAME" \
        || echo "Superuser $DJANGO_SUPERUSER_USERNAME already exists"
fi

if [ "$EAGLE_SEED_DEMO" = "1" ]; then
    python manage.py seed_demo_data --force || echo "Demo data already present"
fi

if [ -n "$EAGLE_CLIENT_TIN" ]; then
    python manage.py ensure_client || echo "Client not created; add one in the admin"
fi

# One process with threads fits the 512 MB free instance; an Excel upload sent
# to the APP inline (no Celery worker) can take a while, hence the long timeout.
exec gunicorn config.wsgi:application \
    --bind "0.0.0.0:${PORT:-8000}" \
    --workers "${WEB_CONCURRENCY:-1}" \
    --threads "${GUNICORN_THREADS:-4}" \
    --timeout "${GUNICORN_TIMEOUT:-300}" \
    --access-logfile -
