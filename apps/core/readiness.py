"""Whether what a request needs answers, for the readiness probe.

The probe is public and unthrottled, so a process runs the checks at most once in `CACHE_SECONDS`,
however often it is asked. Why a part failed goes to the log only.
"""

import logging
import threading
import time

import redis
from django.conf import settings
from django.db import connections

logger = logging.getLogger(__name__)

CACHE_SECONDS = 5
REDIS_TIMEOUT_SECONDS = 2
LOCK_TIMEOUT_SECONDS = 10

# Requests that arrive together wait here for one run of the checks instead of each opening its
# own connections.
_lock = threading.Lock()
# When the checks last ran and what they found.
_last: tuple[float, dict[str, bool]] | None = None


def check_database() -> None:
    """Raises unless Postgres answers a query. DB_CONNECT_TIMEOUT bounds the connection."""
    with connections["default"].cursor() as cursor:
        cursor.execute("SELECT 1")


def check_redis() -> None:
    """Raises unless Redis answers a ping. A client built from a URL tries once."""
    with redis.Redis.from_url(
        settings.REDIS_URL,
        socket_connect_timeout=REDIS_TIMEOUT_SECONDS,
        socket_timeout=REDIS_TIMEOUT_SECONDS,
    ) as client:
        client.ping()


def run_checks() -> dict[str, bool]:
    """Each part's name and whether it answers. Never raises."""
    global _last
    # Nothing bounds a query on a connection that stands, so the run that holds the lock can hang.
    # Waiting for it without a limit would take a thread for every probe.
    if not _lock.acquire(timeout=LOCK_TIMEOUT_SECONDS):
        logger.warning("readiness: the checks still run after %s s", LOCK_TIMEOUT_SECONDS)
        return {"database": False, "redis": False}
    try:
        if _last is None or time.monotonic() - _last[0] >= CACHE_SECONDS:
            found = {}
            for name, check in (("database", check_database), ("redis", check_redis)):
                try:
                    check()
                except Exception:
                    logger.warning("readiness: %s does not answer", name, exc_info=True)
                    found[name] = False
                else:
                    found[name] = True
            _last = (time.monotonic(), found)
        return _last[1]
    finally:
        _lock.release()


def reset_cache() -> None:
    """Forget the last run. For tests."""
    global _last
    with _lock:
        _last = None
