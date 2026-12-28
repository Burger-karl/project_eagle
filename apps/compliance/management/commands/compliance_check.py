"""
Print the watchdog's findings now (the compliance_watchdog task runs every 15 minutes).

    manage.py compliance_check [--app-health] [--alert]
"""

from django.core.management.base import BaseCommand

from apps.compliance import watchdog


class Command(BaseCommand):
    help = "Check the invoice flow, audit trail and configuration for compliance problems"

    def add_arguments(self, parser):
        parser.add_argument("--app-health", action="store_true", help="also call each APP's health check")
        parser.add_argument("--alert", action="store_true", help="email ALERT_EMAIL as the task does")

    def handle(self, app_health=False, alert=False, **options):
        items = watchdog.findings(include_app_health=app_health)
        if not items:
            self.stdout.write(self.style.SUCCESS("No problems found."))
        for f in items:
            style = self.style.ERROR if f["severity"] == watchdog.ERROR else self.style.WARNING
            self.stdout.write(style(f"{f['severity'].upper():8} {f['code']}: {f['message']}"))
        if alert and watchdog.alert(items):
            self.stdout.write("Alert emailed.")
