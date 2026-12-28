# Project Eagle: one image for the web app (default CMD), the Celery worker and Celery beat.
#
#   docker build -t eagle .                          # web demo (Render)
#   docker build -t eagle --build-arg MSODBC=1 .     # + Microsoft ODBC Driver 17, to reach a Sage SQL Server
#
# Debian is pinned (bookworm): the Microsoft package repository is per Debian release.
FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

# unixODBC lets pyodbc import (the Sage modules load it at start-up).
ARG MSODBC=0
RUN apt-get update \
 && apt-get install -y --no-install-recommends unixodbc \
 && if [ "$MSODBC" = "1" ]; then \
        apt-get install -y --no-install-recommends curl ca-certificates gnupg \
     && curl -fsSL https://packages.microsoft.com/keys/microsoft.asc \
          | gpg --dearmor -o /usr/share/keyrings/microsoft-prod.gpg \
     && curl -fsSL https://packages.microsoft.com/config/debian/12/prod.list \
          -o /etc/apt/sources.list.d/mssql-release.list \
     && apt-get update \
     && ACCEPT_EULA=Y apt-get install -y --no-install-recommends msodbcsql17 ; \
    fi \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install -r requirements.txt

COPY . .

# Static files are collected at build time and served by WhiteNoise. The two
# values below only let production settings load here; they are not used at run time.
RUN mkdir -p logs media \
 && sed -i 's/\r$//' deploy/start.sh && chmod +x deploy/start.sh \
 && DJANGO_ENV=production SECRET_KEY=collectstatic-only FIELD_ENCRYPTION_KEYS=collectstatic-only \
    python manage.py collectstatic --noinput \
 && useradd --create-home --uid 1000 eagle \
 && chown -R eagle:eagle /app

USER eagle

EXPOSE 8000
CMD ["./deploy/start.sh"]
