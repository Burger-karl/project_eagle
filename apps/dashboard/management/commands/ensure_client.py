"""
Create the client company a hosted demo submits for, from environment variables.

    python manage.py ensure_client

Render's free plan has no shell, so deploy/start.sh runs this at every start when
EAGLE_CLIENT_TIN is set. It creates the client once and never changes an existing
one (edit it in the admin instead).

    EAGLE_CLIENT_NAME      supplier name on every invoice       (default "Demo Supplier Ltd")
    EAGLE_CLIENT_TIN       supplier TIN                          (required)
    EAGLE_CLIENT_ADDRESS   supplier address                      (default "Lagos, Nigeria")
    EAGLE_CLIENT_EMAIL     supplier email                        (default "invoices@example.com")

The client has no Sage connection (Excel intake only) and uses the global APP
key from the environment (DIGITAX_API_KEY), so no credential is stored on it.
"""
import os

from django.core.management.base import BaseCommand, CommandError

from apps.core.models import ClientCompany


class Command(BaseCommand):
    help = "Create the demo client company from EAGLE_CLIENT_* environment variables (once)."

    def handle(self, *args, **opts):
        tin = os.getenv("EAGLE_CLIENT_TIN", "").strip()
        if not tin:
            raise CommandError("EAGLE_CLIENT_TIN is not set; no client created.")
        name = os.getenv("EAGLE_CLIENT_NAME", "").strip() or "Demo Supplier Ltd"

        existing = ClientCompany.objects.filter(tin=tin).first() or ClientCompany.objects.filter(name=name).first()
        if existing:
            self.stdout.write(f"Client {existing.name} already exists; left unchanged.")
            return

        ClientCompany.objects.create(
            name=name,
            tin=tin,
            address=os.getenv("EAGLE_CLIENT_ADDRESS", "").strip() or "Lagos, Nigeria",
            email=os.getenv("EAGLE_CLIENT_EMAIL", "").strip() or "invoices@example.com",
            is_active=True,
            mssql_server="",      # Excel intake only: System health reports Sage as not used
            mssql_database="",
        )
        self.stdout.write(self.style.SUCCESS(f"Created client {name} (TIN {tin})."))
