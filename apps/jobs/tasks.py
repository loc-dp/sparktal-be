import logging
from datetime import timedelta
from pathlib import Path

from celery import Task, shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.companies.models import Company
from apps.core import llm_usage
from apps.core.documents import ClaudeRead, LlmOutcome, extract_text, is_truncated
from apps.core.llm_retry import (
    MAX_PARSE_RETRIES,
    QUEUED_REAP_AFTER,
    RUNNING_REAP_AFTER,
    RetryLater,
    is_free_failure,
    retry_countdown,
)
from apps.core.models import LlmFeature, LlmTenantKind
from apps.core.purge import delete_in_batches, purge_deadline
from apps.jobs.jd_fields import OfficeRef, has_content, normalize_jd
from apps.jobs.jd_parsing import llm_extract
from apps.jobs.models import JdParse, JdParseStatus, Job

logger = logging.getLogger(__name__)
UNREADABLE = "We couldn't read that job description. Fill the form in yourself."
# For a failure the document did not cause: a later try may work.
TRY_LATER = (
    "We couldn't read that job description right now. "
    "Try again in a few minutes, or fill the form in yourself."
)
OLD_DOC = "We can't read old .doc files. Save the job description as PDF and upload it again."
NOT_A_JD = "That file doesn't look like a job description. Fill the form in yourself."
# A parse only prefills the form on screen; after a day its file is just stored company data.
JD_PARSE_TTL = timedelta(hours=24)


def record_usage(attempt: JdParse, claude: ClaudeRead | None) -> None:
    # An API error brought no reply to pay for: the row keeps a blank model and no tokens.
    if claude is not None and claude.outcome != LlmOutcome.API_ERROR:
        attempt.record_llm_usage(claude.model, claude.input_tokens, claude.output_tokens)


def offices_of(attempt: JdParse) -> list[OfficeRef]:
    return [
        OfficeRef(id=str(office.pk), city=office.city, place=office.place)
        for office in attempt.company.offices.all()
    ]


@shared_task(name="jobs.parse_jd", bind=True, max_retries=MAX_PARSE_RETRIES)
def parse_jd(self: "Task[[str], None]", parse_id: str) -> None:
    retries = self.request.retries
    # `attempts` lets each attempt run once: a copy of an earlier message, delivered while the row
    # waits for its retry, claims nothing.
    claimed = JdParse.objects.filter(
        pk=parse_id, status=JdParseStatus.QUEUED, attempts=retries
    ).update(status=JdParseStatus.RUNNING, started_at=timezone.now())
    if not claimed:
        if not JdParse.objects.filter(pk=parse_id).exists():
            logger.warning("JD parse %s no longer exists", parse_id)
        else:
            logger.info(
                "JD parse %s is not waiting for attempt %s; skipping", parse_id, retries + 1
            )
        return
    attempt = JdParse.objects.select_related("company").get(pk=parse_id)
    try:
        with attempt.file.open("rb") as handle:
            text = extract_text(handle)
            data = handle.read()
        claude = llm_extract(data, attempt.filename, text)
        if claude is not None:
            llm_usage.record_call(
                claude,
                feature=LlmFeature.JD_PARSE,
                tenant_kind=LlmTenantKind.COMPANY,
                tenant_id=attempt.company_id,
                parse_id=attempt.pk,
                attempt=retries + 1,
            )
            attempt.infra_failure = is_free_failure(claude)
        countdown = retry_countdown(claude, retries)
        if countdown is not None:
            raise RetryLater(countdown)
        record_usage(attempt, claude)
        if claude is None or claude.fields is None:
            old_doc = Path(attempt.filename).suffix.lower() == ".doc"
            unread = TRY_LATER if attempt.infra_failure else UNREADABLE
            attempt.mark_failed(OLD_DOC if old_doc else unread)
            return
        fields = normalize_jd(claude.fields, offices_of(attempt), text)
        if not has_content(fields):
            attempt.mark_failed(NOT_A_JD)
            return
        if is_truncated(data, attempt.filename, text):
            fields["truncated"] = True  # absent otherwise
        if not attempt.mark_done(fields):
            logger.warning("JD parse %s was given up or deleted while being read", parse_id)
    except RetryLater as later:
        # The next attempt claims the row again, and only a QUEUED one can be claimed.
        JdParse.objects.filter(pk=parse_id, status=JdParseStatus.RUNNING).update(
            status=JdParseStatus.QUEUED, started_at=None, attempts=retries + 1
        )
        raise self.retry(countdown=later.countdown) from None
    except Exception:
        logger.exception("JD parse %s failed", parse_id)
        attempt.mark_failed(UNREADABLE)


@shared_task(name="jobs.reap_stuck_jd_parses")
def reap_stuck_jd_parses() -> int:
    """Fail the parses that no worker will finish. One conditional update, so a parse that finishes
    at the same moment keeps its own result."""
    now = timezone.now()
    lost = Q(status=JdParseStatus.QUEUED, created_at__lt=now - QUEUED_REAP_AFTER)
    abandoned = Q(status=JdParseStatus.RUNNING, started_at__lt=now - RUNNING_REAP_AFTER)
    return JdParse.objects.filter(lost | abandoned).update(
        status=JdParseStatus.FAILED, error=TRY_LATER, finished_at=now, infra_failure=True
    )


@shared_task(name="jobs.purge_stale_jd_parses")
def purge_stale_jd_parses() -> int:
    """Delete parses older than JD_PARSE_TTL, whatever their status, with their files."""
    removed = 0
    for attempt in JdParse.objects.filter(created_at__lt=timezone.now() - JD_PARSE_TTL).iterator():
        file_name = attempt.file.name if attempt.file else ""
        storage = attempt.file.storage if file_name else None
        attempt.delete()
        if storage is not None and file_name:
            storage.delete(file_name)
        removed += 1
    return removed


@shared_task(name="jobs.purge_old_history")
def purge_old_history() -> int:
    """Delete job and company history rows older than HISTORY_RETENTION_DAYS. Application history
    is the stage timeline the product shows, and is never purged."""
    before = timezone.now() - timedelta(days=settings.HISTORY_RETENTION_DAYS)
    deadline = purge_deadline()
    return sum(
        delete_in_batches(history.filter(history_date__lt=before), deadline=deadline)
        for history in (Job.history, Company.history)
    )
