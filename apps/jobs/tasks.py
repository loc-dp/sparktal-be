import logging
from datetime import timedelta
from pathlib import Path

from celery import shared_task
from django.conf import settings
from django.utils import timezone

from apps.companies.models import Company
from apps.core.documents import ClaudeRead, extract_text
from apps.core.purge import delete_in_batches, purge_deadline
from apps.jobs.jd_fields import OfficeRef, has_content, normalize_jd
from apps.jobs.jd_parsing import llm_extract
from apps.jobs.models import JdParse, JdParseStatus, Job

logger = logging.getLogger(__name__)
UNREADABLE = "We couldn't read that job description. Fill the form in yourself."
OLD_DOC = "We can't read old .doc files. Save the job description as PDF and upload it again."
NOT_A_JD = "That file doesn't look like a job description. Fill the form in yourself."
# A parse only prefills the form on screen; after a day its file is just stored company data.
JD_PARSE_TTL = timedelta(hours=24)


def record_usage(attempt: JdParse, claude: ClaudeRead | None) -> None:
    if claude is not None:
        attempt.record_llm_usage(claude.model, claude.input_tokens, claude.output_tokens)


def offices_of(attempt: JdParse) -> list[OfficeRef]:
    return [
        OfficeRef(id=str(office.pk), city=office.city, place=office.place)
        for office in attempt.company.offices.all()
    ]


@shared_task(name="jobs.parse_jd")
def parse_jd(parse_id: str) -> None:
    claimed = JdParse.objects.filter(pk=parse_id, status=JdParseStatus.QUEUED).update(
        status=JdParseStatus.RUNNING, started_at=timezone.now()
    )
    if not claimed:
        if not JdParse.objects.filter(pk=parse_id).exists():
            logger.warning("JD parse %s no longer exists", parse_id)
        else:
            logger.info("JD parse %s already claimed or finished; skipping", parse_id)
        return
    attempt = JdParse.objects.select_related("company").get(pk=parse_id)
    try:
        with attempt.file.open("rb") as handle:
            text = extract_text(handle)
            data = handle.read()
        claude = llm_extract(data, attempt.filename, text)
        record_usage(attempt, claude)
        if claude is None or claude.fields is None:
            old_doc = Path(attempt.filename).suffix.lower() == ".doc"
            attempt.mark_failed(OLD_DOC if old_doc else UNREADABLE)
            return
        fields = normalize_jd(claude.fields, offices_of(attempt), text)
        if not has_content(fields):
            attempt.mark_failed(NOT_A_JD)
            return
        attempt.mark_done(fields)
    except Exception:
        logger.exception("JD parse %s failed", parse_id)
        attempt.mark_failed(UNREADABLE)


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
