"""Request correlation and shared Prometheus text metrics."""
import contextvars
import json
import logging
import os
import time
import uuid

from starlette.middleware.base import BaseHTTPMiddleware

request_id_var = contextvars.ContextVar("request_id", default="-")
_logger = logging.getLogger("reminders")
if not _logger.handlers:
    _handler = logging.StreamHandler()
    _handler.setFormatter(None)
    _logger.addHandler(_handler)
    _logger.setLevel(logging.INFO)


class JsonFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "timestamp": self.formatTime(record, "%Y-%m-%dT%H:%M:%S%z"),
            "level": record.levelname.lower(),
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", request_id_var.get()),
        }
        for key in ("method", "path", "status_code", "duration_ms"):
            if hasattr(record, key):
                payload[key] = getattr(record, key)
        return json.dumps(payload, separators=(",", ":"))


for _handler in _logger.handlers:
    _handler.setFormatter(JsonFormatter())


class RequestIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request, call_next):
        requested = request.headers.get("X-Request-ID", "")
        request_id = requested if requested and len(requested) <= 128 else str(uuid.uuid4())
        token = request_id_var.set(request_id)
        started = time.perf_counter()
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            logging.getLogger("reminders.http").info(
                "request complete", extra={"request_id": request_id, "method": request.method,
                    "path": request.url.path, "status_code": response.status_code,
                    "duration_ms": round((time.perf_counter() - started) * 1000, 2)})
            return response
        finally:
            request_id_var.reset(token)


def _redis():
    url = os.getenv("REDIS_URL")
    if not url:
        return None
    import redis
    return redis.Redis.from_url(url, decode_responses=True)


_local = {"scheduler_lag_seconds": 0.0, "notifications_sent_total": 0, "notifications_failed_total": 0}


def set_scheduler_lag(seconds: float):
    client = _redis()
    if client:
        client.set("metrics:scheduler_lag_seconds", max(0, seconds))
    else:
        _local["scheduler_lag_seconds"] = max(0, seconds)


def increment(name: str):
    client = _redis()
    if client:
        client.incr("metrics:" + name)
    else:
        _local[name] += 1


def render_metrics(queue_depth: int) -> str:
    client = _redis()
    if client:
        lag = float(client.get("metrics:scheduler_lag_seconds") or 0)
        sent = int(client.get("metrics:notifications_sent_total") or 0)
        failed = int(client.get("metrics:notifications_failed_total") or 0)
    else:
        lag, sent, failed = (_local["scheduler_lag_seconds"], _local["notifications_sent_total"], _local["notifications_failed_total"])
    return (
        "# HELP reminder_scheduler_lag_seconds Age of oldest due reminder.\n"
        "# TYPE reminder_scheduler_lag_seconds gauge\n"
        f"reminder_scheduler_lag_seconds {lag}\n"
        "# HELP reminder_queue_depth Ready Redis queue jobs.\n"
        "# TYPE reminder_queue_depth gauge\n"
        f"reminder_queue_depth {queue_depth}\n"
        "# HELP reminder_notifications_sent_total Successful sends including follow-ups.\n"
        "# TYPE reminder_notifications_sent_total counter\n"
        f"reminder_notifications_sent_total {sent}\n"
        "# HELP reminder_notifications_failed_total Events moved to the dead-letter queue.\n"
        "# TYPE reminder_notifications_failed_total counter\n"
        f"reminder_notifications_failed_total {failed}\n"
    )
