"""Make a copy of production safe to keep on staging.

`scrub` rewrites every personal field the platform stores (people's names, emails, phones,
dates of birth, CV text and files, headhunter profile details), every free-text field written
about a person (chat messages, interview feedback, company notes, approval, placement and
rejection notes), the Django admin log and production's Claude usage, and leaves the business
data staging needs to exercise screens (companies, jobs, stages, Q&A). It runs only through
`manage.py scrub_staging`, which refuses unless STAGING_SCRUB_ALLOWED=true.
"""

import io
from dataclasses import dataclass

from django.contrib.admin.models import LogEntry
from django.contrib.auth.hashers import make_password
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import models, transaction
from django.db.models import CharField, F, Q, Value
from django.db.models.functions import Cast, Concat, Left
from pypdf import PdfWriter

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, CvParse
from apps.chat.models import Message
from apps.core.models import LlmUsage
from apps.exports.models import CvExport
from apps.hiring.models import (
    ApprovalRequest,
    CandidateNote,
    Feedback,
    Interview,
    Placement,
    StageAction,
)
from apps.jobs.models import JdParse, JobChangeRequest
from apps.notifications.models import Notification
from apps.recruiters.models import RecruiterProfile

PLACEHOLDER_NAME = "staging-placeholder.pdf"
PLACEHOLDER_KEY = f"staging/{PLACEHOLDER_NAME}"
SCRUBBED_DOMAIN = "@example.invalid"
APPLICATION_TEXT_FIELDS = ("reason_for_leaving", "motivation", "other_notes", "consultant_note")


@dataclass
class ScrubReport:
    users: int = 0
    candidates: int = 0
    applications: int = 0
    recruiters: int = 0
    files: int = 0
    notifications: int = 0
    notes: int = 0
    admin_log: int = 0
    llm_usage: int = 0

    def __str__(self) -> str:
        return " ".join(f"{name}={value}" for name, value in vars(self).items())


def _short(pk: object) -> str:
    return str(pk)[:8]


def placeholder_key() -> str:
    """Store the one placeholder PDF every CV and attachment points at; return its key."""
    if not default_storage.exists(PLACEHOLDER_KEY):
        writer = PdfWriter()
        writer.add_blank_page(width=595, height=842)
        buffer = io.BytesIO()
        writer.write(buffer)
        # `save` would add a random part, and a second scrub would not find the file.
        default_storage._save(PLACEHOLDER_KEY, ContentFile(buffer.getvalue()))  # type: ignore[attr-defined]
    return PLACEHOLDER_KEY


def _scrub_users(keep: set[str], staff_password: str) -> int:
    from allauth.account.models import EmailAddress

    changed = 0
    unusable = make_password(None)
    for user in User.objects.all():
        if user.email.lower() in keep:
            user.set_password(staff_password)
            user.save(update_fields=["password"])
            continue
        email = f"user-{user.pk}{SCRUBBED_DOMAIN}"
        name = f"User {_short(user.pk)}"
        if user.email == email and user.full_name == name and not user.has_usable_password():
            continue
        User.objects.filter(pk=user.pk).update(email=email, full_name=name, password=unusable)
        EmailAddress.objects.filter(user_id=user.pk).update(email=email)
        changed += 1
    return changed


def _scrub_candidates(key: str) -> int:
    changed = 0
    for candidate in Candidate.objects.all():
        short = _short(candidate.pk)
        target = {
            "full_name": f"Candidate {short}",
            "email": f"candidate-{short}{SCRUBBED_DOMAIN}",
            "phone": "",
            "dob": None,
            "notes": "",
            "client_note": "",
            "cv_filename": PLACEHOLDER_NAME if candidate.cv_file else "",
        }
        file_ok = not candidate.cv_file or candidate.cv_file.name == key
        if file_ok and all(
            (getattr(candidate, field) or None) == (value or None)
            for field, value in target.items()
        ):
            continue
        for field, value in target.items():
            setattr(candidate, field, value)
        if candidate.cv_file:
            candidate.cv_file.name = key
        # save() recomputes the duplicate-check hashes and the search vector from the new values.
        candidate.save()
        changed += 1
    return changed


def _scrub_applications(key: str) -> int:
    blank = dict.fromkeys(APPLICATION_TEXT_FIELDS, "")
    target = {**blank, "cv_file": key, "cv_filename": PLACEHOLDER_NAME}
    stale = Application.objects.exclude(**target)
    changed = stale.update(**target)
    history_target = {**target, "rejected_reason": ""}
    Application.history.exclude(**history_target).update(**history_target)
    return changed


def _scrub_recruiters() -> int:
    return RecruiterProfile.objects.exclude(phone="", bio="", linkedin="").update(
        phone="", bio="", linkedin=""
    )


def _scrub_files(key: str) -> int:
    count = (
        Message.objects.exclude(attachment="")
        .exclude(attachment__isnull=True)
        .exclude(attachment=key)
        .update(attachment=key, attachment_name=PLACEHOLDER_NAME)
    )
    count += CvParse.objects.exclude(file=key, filename=PLACEHOLDER_NAME, fields={}).update(
        file=key, filename=PLACEHOLDER_NAME, fields={}
    )
    count += JdParse.objects.exclude(file=key, filename=PLACEHOLDER_NAME, fields={}).update(
        file=key, filename=PLACEHOLDER_NAME, fields={}
    )
    count += CvExport.objects.exclude(file="").exclude(file__isnull=True).update(file=None)
    return count


def _blank(model: type[models.Model], *fields: str) -> int:
    """Empty `fields` on every row where any of them holds text."""
    holding = Q()
    for field in fields:
        holding |= ~Q(**{field: ""})
    return model._default_manager.filter(holding).update(**dict.fromkeys(fields, ""))


def _relabel(model: type[models.Model], field: str, label: str) -> int:
    """Replace `field` with "<label> <first 8 of pk>" where it holds anything else."""
    text = Concat(Value(f"{label} "), Left(Cast(F("pk"), CharField()), 8), output_field=CharField())
    stale = model._default_manager.exclude(**{field: ""}).exclude(**{field: text})
    return stale.update(**{field: text})


def _scrub_notes() -> int:
    """Free text people wrote about candidates and headhunters."""
    return (
        _relabel(Message, "body", "Message")
        + _blank(Message, "quote_source", "quote_text")
        + _relabel(CandidateNote, "body", "Note")
        + _blank(Feedback, "body")
        + _blank(Interview, "location")
        + _blank(ApprovalRequest, "note", "decision_note")
        + _blank(JobChangeRequest, "review_note")
        + _blank(Placement, "outcome_note", "payout_note")
        + _blank(StageAction, "from_rejected_reason")
        + _blank(Application, "rejected_reason")
        + _blank(RecruiterProfile, "review_note")
    )


def scrub(keep_emails: set[str], staff_password: str) -> ScrubReport:
    """Rewrite every personal field. Idempotent: a second run reports zero changed rows (users
    in `keep_emails` still get `staff_password` set every time)."""
    keep = {email.strip().lower() for email in keep_emails if email.strip()}
    key = placeholder_key()
    with transaction.atomic():
        report = ScrubReport(
            users=_scrub_users(keep, staff_password),
            candidates=_scrub_candidates(key),
            applications=_scrub_applications(key),
            recruiters=_scrub_recruiters(),
            files=_scrub_files(key),
            notes=_scrub_notes(),
        )
        report.notifications, _ = Notification.objects.all().delete()
        # Object names and change messages of admin edits (people's names, emails).
        report.admin_log, _ = LogEntry.objects.all().delete()
        # Production's calls: staging's alerts would report them as its own.
        report.llm_usage, _ = LlmUsage.objects.all().delete()
    return report
