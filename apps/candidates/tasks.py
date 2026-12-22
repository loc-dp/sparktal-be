import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

from celery import shared_task
from django.utils import timezone

from apps.candidates.cv_fields import fill_contacts, normalize_fields
from apps.candidates.llm_parsing import ClaudeRead, llm_extract
from apps.candidates.models import CvParse, CvParseReader, CvParseStatus
from apps.candidates.parsing import extract_text, guess_fields, is_scanned

logger = logging.getLogger(__name__)
UNREADABLE = "We couldn't read that CV. Fill the form in yourself."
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


def read_fields(data: bytes, filename: str, text: str) -> tuple[dict[str, Any], ClaudeRead | None]:
    """Claude first; regex fills the gaps. Every value goes through one gate."""
    scanned = is_scanned(filename, text)
    # A scan's stray text layer ("Scanned with CamScanner") is neither a source nor ground truth.
    source_text = "" if scanned else text
    claude = llm_extract(data, filename, text)
    llm = claude.fields if claude else None
    if llm is not None and llm.get("is_cv") is False:
        raise UnreadableCvError(filename, claude, NOT_A_CV)
    if llm is None and not source_text.strip():
        old_doc = Path(filename).suffix.lower() == ".doc"
        raise UnreadableCvError(filename, claude, OLD_DOC if old_doc else UNREADABLE)
    regex = normalize_fields(guess_fields(source_text), source_text)
    fields = fill_contacts(normalize_fields(llm, source_text), regex, llm) if llm else regex
    fields["source"] = "scanned" if scanned else "text"
    return fields, claude


def record_usage(attempt: CvParse, claude: ClaudeRead | None) -> None:
    if claude is not None:
        attempt.record_llm_usage(claude.model, claude.input_tokens, claude.output_tokens)


@shared_task(name="candidates.parse_cv")
def parse_cv(parse_id: str) -> None:
    claimed = CvParse.objects.filter(pk=parse_id, status=CvParseStatus.QUEUED).update(
        status=CvParseStatus.RUNNING, started_at=timezone.now()
    )
    if not claimed:
        if not CvParse.objects.filter(pk=parse_id).exists():
            logger.warning("CV parse %s no longer exists", parse_id)
        else:
            logger.info("CV parse %s already claimed or finished; skipping", parse_id)
        return
    attempt = CvParse.objects.get(pk=parse_id)
    try:
        with attempt.file.open("rb") as handle:
            text = extract_text(handle)
            data = handle.read()
        fields, claude = read_fields(data, attempt.filename, text)
        record_usage(attempt, claude)
        reader = CvParseReader.CLAUDE if claude and claude.fields else CvParseReader.RULES
        attempt.mark_done(fields, reader)
    except UnreadableCvError as error:
        logger.info("CV parse %s found nothing to read", parse_id)
        record_usage(attempt, error.claude)
        attempt.mark_failed(error.message)
    except Exception:
        logger.exception("CV parse %s failed", parse_id)
        attempt.mark_failed(UNREADABLE)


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
