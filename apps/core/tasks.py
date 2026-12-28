import logging
import smtplib
from collections.abc import Sequence
from datetime import datetime, timedelta
from decimal import Decimal
from zoneinfo import ZoneInfo

from celery import shared_task
from django.conf import settings
from django.core.cache import cache
from django.core.mail import EmailMultiAlternatives
from django.core.management import call_command
from django.db.models import Count
from django.utils import timezone

from apps.core.documents import LlmOutcome
from apps.core.llm_usage import summarise
from apps.core.models import LlmUsage
from apps.core.purge import delete_in_batches

logger = logging.getLogger(__name__)

# The alerts' day, and how long an "already sent" marker is kept: longer than that day.
ALERT_DAY_ZONE = ZoneInfo("Asia/Ho_Chi_Minh")
ALERT_MARKER_SECONDS = 2 * 24 * 60 * 60
# When failing calls are worth a mail.
FAILURE_WINDOW = timedelta(hours=1)
FAILURE_ALERT_CALLS = 5
# The key, the billing or the model: no document causes these, and every other call fails too.
REFUSED_STATUSES = frozenset({401, 402, 403, 404})


@shared_task(ignore_result=False)
def ping() -> str:
    """Smoke task used to prove the Celery wiring (eager in tests)."""
    return "pong"


@shared_task(name="core.clear_expired_sessions")
def clear_expired_sessions() -> None:
    """Purge expired rows from `django_session` so the table does not grow unbounded."""
    call_command("clearsessions")


@shared_task(
    name="core.send_email",
    autoretry_for=(smtplib.SMTPException, OSError),
    retry_backoff=True,
    retry_jitter=True,
    max_retries=3,
)
def send_email_task(
    *,
    subject: str,
    body: str,
    from_email: str,
    to: Sequence[str],
    html_body: str | None = None,
) -> None:
    """Send a non-blocking notification email on a worker with retry on transient SMTP errors."""
    message = EmailMultiAlternatives(subject=subject, body=body, from_email=from_email, to=list(to))
    if html_body:
        message.attach_alternative(html_body, "text/html")
    message.send()


@shared_task(name="core.alert_llm_spend")
def alert_llm_spend() -> bool:
    """Mail ops when Claude costs too much or fails for everyone; at most one mail of each kind
    for a day. Returns whether a mail was queued now.

    Spend: a day's estimated cost reached `LLM_DAILY_SPEND_ALERT_USD` (0 turns this one off). In
    the first hour after midnight the day before is checked too: no run of its own saw its last
    minutes. Failures: see `_alert_about_failures`.
    """
    now = timezone.localtime(timezone=ALERT_DAY_ZONE)
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [today - timedelta(days=1), today] if now.hour == 0 else [today]
    limit: Decimal = settings.LLM_DAILY_SPEND_ALERT_USD
    queued = [_alert_about_spend(midnight, limit) for midnight in days] if limit > 0 else []
    queued.append(_alert_about_failures(now))
    return any(queued)


def _alert_about_spend(midnight: datetime, limit: Decimal) -> bool:
    """Queue the mail about the day that starts at `midnight`, unless it was queued before."""
    day = midnight.date().isoformat()
    spend = summarise(
        LlmUsage.objects.filter(
            created_at__gte=midnight, created_at__lt=midnight + timedelta(days=1)
        )
    )
    if spend["cost_usd"] < limit:
        return False
    amount = f"US${spend['cost_usd']:.2f}"
    lines = [
        f"Claude has cost an estimated {amount} on {day} (Asia/Ho_Chi_Minh).",
        f"The daily alert limit is US${limit}.",
        f"Calls: {spend['calls']}.",
    ]
    if spend["unknown_cost"]:
        lines.append(f"Calls with an unknown cost, not in the amount: {spend['unknown_cost']}.")
    return _mail_ops_once(
        [f"llm-spend-alert:{day}"], f"Sparktal: Claude spend reached {amount} on {day}", lines
    )


def _alert_about_failures(now: datetime) -> bool:
    """Queue the mail about the calls of the last hour, unless it was queued today.

    There are two kinds, each with its own marker, so a short outage in the morning does not hide a
    dead key in the afternoon. One call refused for the account or the model is enough: every other
    call fails the same way. Any other error may pass or be one document's, so it takes several, and
    at least half of the calls that were not refused. Both kinds at once share one mail.
    """
    calls = LlmUsage.objects.filter(created_at__gte=now - FAILURE_WINDOW).exclude(
        outcome=LlmOutcome.FALLBACK
    )
    by_status: dict[int | None, int] = dict(
        calls.filter(outcome=LlmOutcome.API_ERROR)
        .order_by("status_code")  # replaces the model's ordering, which would split the groups
        .values_list("status_code")
        .annotate(Count("pk"))
    )
    failed, total = sum(by_status.values()), calls.count()
    refused = sum(count for status, count in by_status.items() if status in REFUSED_STATUSES)
    others = failed - refused
    outage = others >= FAILURE_ALERT_CALLS and others * 2 >= total - refused
    if not refused and not outage:
        return False
    lines = [f"{failed} of {total} calls to Claude failed in the last hour."]
    for status, count in by_status.items():
        name = (
            "No status (a timeout or a lost connection)" if status is None else f"Status {status}"
        )
        lines.append(f"{name}: {count}.")
    day = now.date().isoformat()
    markers = [f"llm-failure-alert:{day}"] if outage else []
    subject = f"Sparktal: Claude calls are failing on {day}"
    if refused:
        lines.append(
            "401, 402, 403 or 404 means that the API key, the billing or the model name is wrong."
        )
        markers.append(f"llm-refused-alert:{day}")
        subject = f"Sparktal: Claude refuses our calls on {day}"
    return _mail_ops_once(markers, subject, lines)


def _mail_ops_once(markers: list[str], subject: str, lines: list[str]) -> bool:
    """Queue the mail unless every one of `markers` says it was queued before; returns whether it
    was now."""
    if not settings.SPARKTAL_OPS_EMAIL:
        logger.warning("SPARKTAL_OPS_EMAIL is empty, so this was not mailed: %s", subject)
        return False
    added = [marker for marker in markers if cache.add(marker, 1, ALERT_MARKER_SECONDS)]
    if not added:
        return False
    try:
        send_email_task.delay(
            subject=subject,
            body="\n".join([*lines, "For details, see Django admin, LLM usage."]),
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[settings.SPARKTAL_OPS_EMAIL],
        )
    except Exception:
        cache.delete_many(added)  # Nothing is queued: the next run must try again.
        raise
    return True


@shared_task(name="core.purge_llm_usage")
def purge_llm_usage() -> int:
    """Delete the usage rows older than `LLM_USAGE_RETENTION_DAYS`; 0 keeps every row."""
    days: int = settings.LLM_USAGE_RETENTION_DAYS
    if days <= 0:
        return 0
    cutoff = timezone.now() - timedelta(days=days)
    return delete_in_batches(LlmUsage.objects.filter(created_at__lt=cutoff))
