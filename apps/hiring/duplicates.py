"""Duplicates as the company sees them: who owns the candidate, and asking Sparktal to look again.

The owner is named to company users only; recruiter payloads never carry it (ruling P16).
"""

import calendar
from collections.abc import Collection, Iterable
from datetime import date, datetime
from typing import TypedDict
from uuid import UUID

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.duplicates import DEFAULT_WINDOW_MONTHS
from apps.candidates.models import Application, Stage
from apps.core.errors import coded
from apps.hiring.emails import notify_ops_duplicate_review
from apps.hiring.workflow import StageConflict
from apps.jobs.access import can_view_job, visible_among
from apps.notifications.emitters import emit_duplicate_review

NOT_A_DUPLICATE = coded(
    "Only a duplicate submission can be sent to Sparktal for a second look.", "not_a_duplicate"
)
ALREADY_REQUESTED = coded(
    "Sparktal is already looking at this duplicate.", "duplicate_review_requested"
)
NO_LONGER_NEW = coded(
    "This candidate has moved on since you opened the page. Refresh to see where they are now.",
    "stage_conflict",
)


class DuplicateOwner(TypedDict):
    recruiter_nickname: str
    owned_until: date
    first_submitted_at: datetime
    stage: str | None


def _add_months(moment: date, months: int) -> date:
    year_shift, month_index = divmod(moment.month - 1 + months, 12)
    year, month = moment.year + year_shift, month_index + 1
    return moment.replace(
        year=year, month=month, day=min(moment.day, calendar.monthrange(year, month)[1])
    )


def owned_until(application: Application) -> date | None:
    """The day the agency's hold on this candidate at this company ends, for an original
    submission: twelve months from its own first submission, by the rule `duplicate_owner` uses.

    A duplicate holds nothing (its `duplicate_owner` says who does), so it gets None.
    """
    if application.is_duplicate or application.duplicate_of_id is not None:
        return None
    return _add_months(timezone.localtime(application.submitted_at).date(), DEFAULT_WINDOW_MONTHS)


def visible_first_jobs(viewer: User, applications: Iterable[Application]) -> set[UUID]:
    """`duplicate_owner`'s `visible_job_ids` for a list of rows: of the jobs their first
    submissions sit on, those `viewer` sees. Load `duplicate_of` with the rows."""
    return visible_among(
        viewer,
        (row.duplicate_of.job_id for row in applications if row.duplicate_of is not None),
    )


def duplicate_owner(
    application: Application, viewer: User, *, visible_job_ids: Collection[UUID] | None = None
) -> DuplicateOwner | None:
    """The agency that submitted the candidate first, and how long it keeps them.

    `stage` is the first application's stage, shown only when `viewer` can see its job. A list
    passes `visible_job_ids` (`visible_first_jobs` of its rows), so a non-admin viewer costs no
    query per row.
    """
    first = application.duplicate_of
    if not application.is_duplicate or first is None:
        return None
    submitted = timezone.localtime(first.submitted_at)
    return {
        "recruiter_nickname": first.recruiter.nickname,
        "owned_until": _add_months(submitted.date(), DEFAULT_WINDOW_MONTHS),
        "first_submitted_at": first.submitted_at,
        "stage": first.stage if _may_see(viewer, first, visible_job_ids) else None,
    }


def _may_see(viewer: User, first: Application, visible_job_ids: Collection[UUID] | None) -> bool:
    if visible_job_ids is not None:
        return first.job_id in visible_job_ids
    return can_view_job(viewer, first.job)


def request_duplicate_review(application: Application, user: User) -> None:
    """Flag a new duplicate for Sparktal and email ops once; the second ask is a conflict."""
    with transaction.atomic():
        current = Application.objects.select_for_update().get(pk=application.pk)
        if not current.is_duplicate:
            raise StageConflict(NOT_A_DUPLICATE)
        if current.duplicate_review_requested_at is not None:
            raise StageConflict(ALREADY_REQUESTED)
        if current.stage != Stage.NEW:
            raise StageConflict(NO_LONGER_NEW)
        current.duplicate_review_requested_at = timezone.now()
        current.duplicate_review_requested_by = user
        current.save(
            update_fields=["duplicate_review_requested_at", "duplicate_review_requested_by"]
        )
        transaction.on_commit(lambda: notify_ops_duplicate_review(current))
        emit_duplicate_review(current)
