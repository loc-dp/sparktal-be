"""Delete old rows a batch at a time, for the retention tasks."""

import logging
import time
from typing import Any

from django.conf import settings
from django.db import models

logger = logging.getLogger(__name__)


def purge_deadline() -> float:
    """The `time.monotonic()` after which a purge starting now takes no new batch: three quarters
    of the soft time limit, so the task ends by itself and the next day's run takes the rest."""
    soft_limit: int = settings.CELERY_TASK_SOFT_TIME_LIMIT
    return time.monotonic() + soft_limit * 0.75


def delete_in_batches(
    queryset: models.QuerySet[Any], *, batch_size: int = 1000, deadline: float | None = None
) -> int:
    """Delete the rows of `queryset`, `batch_size` at a time, and return how many went.

    Call it outside a transaction: then each batch commits by itself, no lock is held for long,
    and a purge that is cut short keeps what it did. It ends after as many rows as matched at the
    start, so rows that keep arriving cannot keep it going; when a batch deletes nothing; or at
    `deadline`, by default `purge_deadline()`, with a warning that says how many are left. Tasks
    that purge twice pass one deadline to both.
    """
    if deadline is None:
        deadline = purge_deadline()
    label = queryset.model._meta.label
    remaining = queryset.count()
    removed = 0
    while remaining > 0:
        if time.monotonic() >= deadline:
            logger.warning(
                "The purge of %s ran out of time: %d old rows wait for the next run",
                label,
                remaining,
            )
            break
        pks = list(queryset.order_by().values_list("pk", flat=True)[: min(batch_size, remaining)])
        # The delete keeps the queryset's filter: a row that changed since it was picked stays.
        gone = queryset.filter(pk__in=pks).delete()[1].get(label, 0)
        if not gone:
            break
        removed += gone
        remaining -= len(pks)
    return removed
