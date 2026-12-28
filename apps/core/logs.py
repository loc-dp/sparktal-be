"""The log format: every line says which request or task, and which user, wrote it."""

import json
import logging
from datetime import datetime

from apps.core.request_id import request_id_var, user_id_var


class ContextFilter(logging.Filter):
    """Adds `request_id` and `user_id` to a record. It drops none."""

    def filter(self, record: logging.LogRecord) -> bool:
        request_id = request_id_var.get()
        if request_id == "-":
            # Django logs a 4xx after the middleware has returned, with the request beside it.
            request_id = getattr(getattr(record, "request", None), "request_id", "-")
        record.request_id = request_id
        record.user_id = user_id_var.get()
        return True


class JsonFormatter(logging.Formatter):
    """One JSON object a line."""

    def format(self, record: logging.LogRecord) -> str:
        return json.dumps(
            {
                "time": datetime.fromtimestamp(record.created).astimezone().isoformat(),
                "level": record.levelname,
                "logger": record.name,
                "message": record.getMessage(),
                "request_id": getattr(record, "request_id", "-"),
                "user_id": getattr(record, "user_id", "-"),
                "exc_info": self.formatException(record.exc_info) if record.exc_info else None,
            }
        )
