"""Celery tasks for System Integrator monitoring."""

import logging

from celery import shared_task

logger = logging.getLogger("apps.compliance")


@shared_task(name="apps.compliance.tasks.compliance_watchdog", soft_time_limit=240, time_limit=300)
def compliance_watchdog():
    """Check the invoice flow, the audit trail and the APPs; alert on problems."""
    from apps.compliance import watchdog

    items = watchdog.findings(include_app_health=True)
    sent = watchdog.alert(items)
    return {"findings": len(items), "alert_sent": sent}
