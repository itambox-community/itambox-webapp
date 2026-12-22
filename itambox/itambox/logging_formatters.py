import json
import logging
from datetime import datetime, timezone


class JsonLogFormatter(logging.Formatter):
    """Render each log record as one JSON object per line.

    Pure standard library: the formatter is deliberately independent of any
    third-party structured-logging package so the core image needs no extra
    dependency. The log filter attached to the console handler populates
    ``request_id`` and ``tenant_id`` from the active context before the record
    reaches this formatter.
    """

    def format(self, record):
        timestamp = datetime.fromtimestamp(record.created, tz=timezone.utc)
        payload = {
            "timestamp": timestamp.isoformat().replace("+00:00", "Z"),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
            "request_id": getattr(record, "request_id", "-"),
            "tenant_id": getattr(record, "tenant_id", "-"),
        }
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str, separators=(",", ":"))
