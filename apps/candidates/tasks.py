import logging
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

from celery import Task, shared_task
from django.conf import settings
from django.db.models import Q
from django.utils import timezone

from apps.candidates.cv_fields import fill_contacts, normalize_fields
from apps.candidates.llm_parsing import ClaudeRead, is_enabled, llm_extract
from apps.candidates.models import CvParse, CvParseReader, CvParseStatus
from apps.candidates.parsing import extract_text, guess_fields, is_scanned
from apps.core import llm_usage
from apps.core.documents import LlmOutcome, is_truncated
from apps.core.llm_retry import (
    MAX_PARSE_RETRIES,
    QUEUED_REAP_AFTER,
    RUNNING_REAP_AFTER,
    RetryLater,
    is_free_failure,
    retry_countdown,
)
from apps.core.models import LlmFeature, LlmTenantKind

logger = logging.getLogger(__name__)
UNREADABLE = "We couldn't read that CV. Fill the form in yourself."
# For a parse no worker finished, or a file only Claude can read while it does not answer: a later
# try may work.
TRY_LATER = (
    "We couldn't read that CV right now. Try again in a few minutes, or fill the form in yourself."
)
OLD_DOC = "We can't read old .doc files. Save the CV as PDF and upload it again."
NOT_A_CV = "That file doesn't look like a CV. Fill the form in yourself."
# A parse only prefills the form on screen; after a day its file and fields are just stored PII.
CV_PARSE_TTL = timedelta(hours=24)


class UnreadableCvError(Exception):
    """Nothing usable came out of the file; `message` tells the recruiter why."""

    def __init__(self, filename: str, claude: ClaudeRead | None, message: str = UNREADABLE) -> None:
        super().__init__(filename)
        self.claude = claude
        self.message = message


def read_fields(
    data: bytes,
    filename: str,
    text: str,
    after_call: Callable[[ClaudeRead], None] | None = None,
) -> tuple[dict[str, Any], ClaudeRead | None]:
    """Claude first; regex fills the gaps. Every value goes through one gate.

    `after_call` sees Claude's read before anything is made of it, and may raise to stop here.
    """
    scanned = is_scanned(filename, text)
    # A scan's stray text layer ("Scanned with CamScanner") is neither a source nor ground truth.
    source_text = "" if scanned else text
    claude = llm_extract(data, filename, text)
    if claude is not None and after_call is not None:
        after_call(claude)
    llm = claude.fields if claude else None
    if llm is not None and llm.get("is_cv") is False:
        raise UnreadableCvError(filename, claude, NOT_A_CV)
    if llm is None and not source_text.strip():
        old_doc = Path(filename).suffix.lower() == ".doc"
        unread = TRY_LATER if claude is not None and is_free_failure(claude) else UNREADABLE
        raise UnreadableCvError(filename, claude, OLD_DOC if old_doc else unread)
    regex = normalize_fields(guess_fields(source_text), source_text)
    fields = fill_contacts(normalize_fields(llm, source_text), regex, llm) if llm else regex
    fields["source"] = "scanned" if scanned else "text"
    # The rules read the whole text of anything but a PDF; only Claude is sent just the start.
    reader_saw_a_cut = bool(llm) or Path(filename).suffix.lower() == ".pdf"
    if reader_saw_a_cut and is_truncated(data, filename, text):
        fields["truncated"] = True  # absent otherwise
    return fields, claude


def record_usage(attempt: CvParse, claude: ClaudeRead | None) -> None:
    # An API error brought no reply to pay for: the row keeps a blank model and no tokens.
    if claude is not None and claude.outcome != LlmOutcome.API_ERROR:
        attempt.record_llm_usage(claude.model, claude.input_tokens, claude.output_tokens)


@shared_task(name="candidates.parse_cv", bind=True, max_retries=MAX_PARSE_RETRIES)
def parse_cv(self: "Task[[str], None]", parse_id: str) -> None:
    retries = self.request.retries
    # `attempts` lets each attempt run once: a copy of an earlier message, delivered while the row
    # waits for its retry, claims nothing.
    claimed = CvParse.objects.filter(
        pk=parse_id, status=CvParseStatus.QUEUED, attempts=retries
    ).update(status=CvParseStatus.RUNNING, started_at=timezone.now())
    if not claimed:
        if not CvParse.objects.filter(pk=parse_id).exists():
            logger.warning("CV parse %s no longer exists", parse_id)
        else:
            logger.info(
                "CV parse %s is not waiting for attempt %s; skipping", parse_id, retries + 1
            )
        return
    attempt = CvParse.objects.get(pk=parse_id)

    def after_call(claude: ClaudeRead) -> None:
        llm_usage.record_call(
            claude,
            feature=LlmFeature.CV_PARSE,
            tenant_kind=LlmTenantKind.RECRUITER,
            tenant_id=attempt.owner_id,
            parse_id=attempt.pk,
            attempt=retries + 1,
        )
        attempt.infra_failure = is_free_failure(claude)
        countdown = retry_countdown(claude, retries)
        if countdown is not None:
            raise RetryLater(countdown)

    try:
        with attempt.file.open("rb") as handle:
            text = extract_text(handle)
            data = handle.read()
        fields, claude = read_fields(data, attempt.filename, text, after_call=after_call)
        record_usage(attempt, claude)
        reader = CvParseReader.CLAUDE if claude and claude.fields else CvParseReader.RULES
        if not attempt.mark_done(fields, reader):
            logger.warning("CV parse %s was given up or deleted while being read", parse_id)
        elif reader == CvParseReader.RULES and is_enabled():
            llm_usage.record_fallback(
                feature=LlmFeature.CV_PARSE,
                tenant_kind=LlmTenantKind.RECRUITER,
                tenant_id=attempt.owner_id,
                parse_id=attempt.pk,
                attempt=retries + 1,
                model=settings.CV_PARSE_MODEL,
            )
    except RetryLater as later:
        # The next attempt claims the row again, and only a QUEUED one can be claimed.
        CvParse.objects.filter(pk=parse_id, status=CvParseStatus.RUNNING).update(
            status=CvParseStatus.QUEUED, started_at=None, attempts=retries + 1
        )
        raise self.retry(countdown=later.countdown) from None
    except UnreadableCvError as error:
        logger.info("CV parse %s found nothing to read", parse_id)
        record_usage(attempt, error.claude)
        attempt.mark_failed(error.message)
    except Exception:
        logger.exception("CV parse %s failed", parse_id)
        attempt.mark_failed(UNREADABLE)


@shared_task(name="candidates.reap_stuck_cv_parses")
def reap_stuck_cv_parses() -> int:
    """Fail the parses that no worker will finish. One conditional update, so a parse that finishes
    at the same moment keeps its own result."""
    now = timezone.now()
    lost = Q(status=CvParseStatus.QUEUED, created_at__lt=now - QUEUED_REAP_AFTER)
    abandoned = Q(status=CvParseStatus.RUNNING, started_at__lt=now - RUNNING_REAP_AFTER)
    return CvParse.objects.filter(lost | abandoned).update(
        status=CvParseStatus.FAILED, error=TRY_LATER, finished_at=now, infra_failure=True
    )


@shared_task(name="candidates.purge_stale_cv_parses")
def purge_stale_cv_parses() -> int:
    """Delete parses older than CV_PARSE_TTL, whatever their status, with their files."""
    removed = 0
    for attempt in CvParse.objects.filter(created_at__lt=timezone.now() - CV_PARSE_TTL).iterator():
        file_name = attempt.file.name if attempt.file else ""
        storage = attempt.file.storage if file_name else None
        attempt.delete()
        if storage is not None and file_name:
            storage.delete(file_name)
        removed += 1
    return removed
