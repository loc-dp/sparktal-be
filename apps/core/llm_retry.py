"""When a parse task asks Claude again, and which failures cost the user nothing.

Celery waits between attempts, not the SDK: a sleep inside the worker holds one of its few
processes, and the SDK's own retries leave no usage row."""

from __future__ import annotations

import math
from datetime import timedelta

from apps.core.documents import ClaudeRead, LlmOutcome

# One attempt and two retries: after the last one a CV falls back to the rules and a JD fails.
MAX_PARSE_RETRIES = 2
RETRY_COUNTDOWNS = (10, 30)
# Asked to wait longer than this, we give up: someone is looking at a spinner.
MAX_RETRY_AFTER_SECONDS = 30
# A parse still open after this long is failed, never run again: the form stopped waiting for it.
# Queued counts from the upload: the message was lost or never sent, or the queue was that long. It
# can also fail a row that waited long and is now only waiting for its retry. That is accepted: the
# form gave up minutes ago, the retry then makes no call, and the row is not charged.
# Running: the hard limit is 150 s, so the worker died.
QUEUED_REAP_AFTER = timedelta(minutes=10)
RUNNING_REAP_AFTER = timedelta(minutes=5)
# Statuses a document can cause: bad request, too large, unprocessable.
DOCUMENT_STATUSES = frozenset({400, 413, 422})
# Free failures still cost storage and worker time, so an owner may start this many times the daily
# quota in all, free or not.
CEILING_PER_QUOTA = 2


class RetryLater(Exception):
    """This attempt failed in a way that may pass; try again in `countdown` seconds."""

    def __init__(self, countdown: int) -> None:
        super().__init__(countdown)
        self.countdown = countdown


def retry_countdown(reply: ClaudeRead | None, retries: int) -> int | None:
    """Seconds until the next attempt after `retries` retries, or None when this one is final."""
    if reply is None or not reply.retryable or retries >= MAX_PARSE_RETRIES:
        return None
    retry_after = reply.retry_after or 0
    if retry_after > MAX_RETRY_AFTER_SECONDS:
        return None
    return max(RETRY_COUNTDOWNS[retries], math.ceil(retry_after))


def is_free_failure(reply: ClaudeRead) -> bool:
    """Whether the parse is not charged to the quota: Claude gave no reply, and the document is not
    why. A call cut by the soft limit counts, see `documents._failed_call`."""
    return (
        reply.outcome == LlmOutcome.API_ERROR
        and not reply.hit_soft_limit
        and reply.status_code not in DOCUMENT_STATUSES
    )
