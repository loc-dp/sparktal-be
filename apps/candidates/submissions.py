"""Putting a candidate forward for a job: the application, its own copy of the CV, the duplicate
check and who is told. Who may submit what to which job is the caller's check."""

from __future__ import annotations

from typing import Any

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction

from apps.candidates.duplicates import find_duplicate, lock_company_candidate_hashes
from apps.candidates.models import Application, Candidate, Stage
from apps.core.files import staged_file
from apps.jobs.models import Job
from apps.notifications.emitters import emit_duplicate, emit_new_cv
from apps.recruiters.models import RecruiterProfile


class AlreadySubmitted(Exception):
    """This candidate is already on this job."""


class NoCv(Exception):
    """No file came with the submission and the pool holds no CV of the candidate."""


def submit_candidate(
    *,
    job: Job,
    recruiter: RecruiterProfile,
    candidate: Candidate,
    cv_file: UploadedFile[Any] | None,
    reason_for_leaving: str,
    motivation: str,
    other_notes: str,
    consultant_note: str,
) -> Application:
    """The new application, with `cv_file` or else a copy of the candidate's pool CV.

    The CV is stored before the transaction, so no lock is held during an upload; the check under
    the lock decides, and `staged_file` deletes the CV of a submission that did not go through.
    """
    if Application.objects.filter(job=job, candidate=candidate).exists():
        raise AlreadySubmitted
    if cv_file is None and not candidate.cv_file:
        raise NoCv
    filename = (cv_file.name if cv_file is not None else candidate.cv_filename) or "cv.pdf"
    content: ContentFile[bytes] | UploadedFile[Any] | None = cv_file
    if content is None:
        with candidate.cv_file.open("rb") as handle:
            content = ContentFile(handle.read())
    application = Application(
        job=job,
        candidate=candidate,
        recruiter=recruiter,
        stage=Stage.NEW,
        reason_for_leaving=reason_for_leaving,
        motivation=motivation,
        other_notes=other_notes,
        consultant_note=consultant_note,
        cv_filename=filename,
    )
    try:
        with staged_file(application, "cv_file", filename, content) as staged:
            with transaction.atomic():
                transaction.on_commit(staged.keep)
                lock_company_candidate_hashes(job.company_id, candidate)
                if Application.objects.filter(job=job, candidate=candidate).exists():
                    raise AlreadySubmitted
                match = find_duplicate(job.company, candidate)
                application.is_duplicate = match is not None
                application.duplicate_of = match
                application.cv_file = staged.name
                application.save()
                emit_new_cv(application)
                if application.is_duplicate:
                    emit_duplicate(application)
            staged.keep()
    except IntegrityError as error:
        raise AlreadySubmitted from error
    return application
