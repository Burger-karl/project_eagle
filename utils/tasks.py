"""
Run a Celery task now when Redis is not there.

`task.delay()` with no reachable broker does not fail fast: kombu retries the
connection for about two minutes and then raises, so a dashboard button hangs and
ends in a 500. Views call `run_or_queue()` instead: queue the task when the broker
answers, otherwise run it in this process and return its result.
"""
import logging
import time

logger = logging.getLogger("apps.invoices")

_REACHABLE_TTL = 30  # seconds a broker check is trusted
_last_check = {"at": 0.0, "ok": False}


def broker_reachable(url=None, timeout=2.0) -> bool:
    """Can Celery's broker (Redis) be reached? Answers within `timeout` seconds."""
    try:
        from config.celery import app
        with app.connection_for_write(url) as conn:
            conn.ensure_connection(max_retries=1, timeout=timeout)
        return True
    except Exception:
        return False


def broker_up() -> bool:
    """broker_reachable(), remembered for a few seconds so a busy page does not re-check every call."""
    now = time.monotonic()
    if now - _last_check["at"] > _REACHABLE_TTL:
        _last_check.update(at=now, ok=broker_reachable())
    return _last_check["ok"]


def run_or_queue(task, *args) -> dict:
    """
    {"queued": True, "task_id": ...}              when the broker took it
    {"queued": False, "result": ..., "error": ...} when it ran here because Redis is down
    """
    if broker_up():
        try:
            return {"queued": True, "task_id": task.delay(*args).id}
        except Exception as exc:  # broker went away between the check and the send
            logger.warning(f"[Tasks] Could not queue {task.name}: {exc}; running it now")
            _last_check.update(at=time.monotonic(), ok=False)
    logger.info(f"[Tasks] Redis not reachable: running {task.name} in-process")
    outcome = task.apply(args=args)
    error = str(outcome.result) if outcome.failed() else None
    return {"queued": False, "result": None if error else outcome.result, "error": error}
