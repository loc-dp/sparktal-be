"""The only place stage rules live: which commands an application allows, and running them.

Views ask `available_actions` for the buttons and call the commands; a command that no
longer fits the stage (someone else moved the candidate first) raises StageConflict.
Every command logs a `StageAction` (apps/hiring/actions.py) in its transaction; `actor` is
None only for scripts, and nobody can undo such an action.
"""

from datetime import date, datetime
from typing import Any
from uuid import UUID

from django.db import IntegrityError, models, transaction
from django.db.models import Max
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.core.errors import coded
from apps.hiring.actions import Snapshot, record_action, snapshot
from apps.hiring.discussion import post_system_message
from apps.hiring.models import (
    ApprovalRequest,
    ApprovalStatus,
    Interview,
    InterviewFormat,
    StageAction,
    StageActionKind,
)
from apps.hiring.placements import create_placement
from apps.jobs.access import can_view_job
from apps.notifications.emitters import emit_stage_changed

STAGE_MOVED = coded(
    "This candidate has moved on since you opened the page. Refresh to see where they are now.",
    "stage_conflict",
)
ALREADY_PENDING = coded(
    "An approval request is already waiting for this candidate.", "approval_pending"
)
ALREADY_DECIDED = coded("This approval request has already been decided.", "approval_decided")


class Action(models.TextChoices):
    MOVE_FORWARD = "move_forward", "Move forward"
    SET_INTERVIEW = "set_interview", "Set interview"
    NEXT_INTERVIEW = "next_interview", "Next interview"
    REQUEST_APPROVAL = "request_approval", "Request approval"
    OFFER = "offer", "Offer"
    HIRE = "hire", "Mark hired"
    ARCHIVE = "archive", "Archive"


APPLICANT_STAGES = frozenset({Stage.SHORTLISTED, Stage.NEW})
# Where an approved request takes the application.
APPROVED_NEXT = {
    Stage.SHORTLISTED: Stage.SCREEN,
    Stage.NEW: Stage.SCREEN,
    Stage.SCREEN: Stage.INTERVIEW,
}


class StageConflict(Exception):
    """The command does not fit the application's current stage."""


def _waiting(application: Application) -> ApprovalRequest | None:
    return (
        application.approval_requests.filter(status=ApprovalStatus.PENDING)
        .select_related("approver", "requested_by")
        .first()
    )


_UNSET = object()


def _approver_gone(approval: ApprovalRequest) -> bool:
    """An approver who was deactivated or lost the job can never decide."""
    approver = approval.approver
    return not approver.is_active or not can_view_job(approver, approval.application.job)


def pending_approval(application: Application) -> ApprovalRequest | None:
    """The open request, unless its approver can no longer decide it."""
    approval = _waiting(application)
    if approval is None or _approver_gone(approval):
        return None
    return approval


def last_decline(
    application: Application, *, pending: ApprovalRequest | object | None = _UNSET
) -> ApprovalRequest | None:
    """The newest decline at the current stage, until someone asks again or the stage moves."""
    current_pending = pending_approval(application) if pending is _UNSET else pending
    if current_pending is not None:
        return None
    return (
        application.approval_requests.filter(
            status=ApprovalStatus.DECLINED, stage=application.stage
        )
        .select_related("approver")
        .order_by("-decided_at")
        .first()
    )


def stage_actions(stage: str, *, has_rounds: bool) -> list[Action]:
    """What the stage offers, before the approval check: primary first, then the secondary
    one, then Archive. `has_rounds` says an interview round exists, for the Interview stage."""
    if stage in APPLICANT_STAGES:
        actions = [Action.MOVE_FORWARD, Action.REQUEST_APPROVAL]
    elif stage == Stage.SCREEN:
        actions = [Action.SET_INTERVIEW, Action.REQUEST_APPROVAL]
    elif stage == Stage.INTERVIEW:
        actions = [Action.NEXT_INTERVIEW if has_rounds else Action.SET_INTERVIEW, Action.OFFER]
    elif stage == Stage.OFFER:
        actions = [Action.HIRE]
    else:
        return []
    return [*actions, Action.ARCHIVE]


def _has_interviews(application: Application) -> bool:
    prefetched = getattr(application, "_prefetched_objects_cache", None)
    if prefetched is not None and "interviews" in prefetched:
        return bool(prefetched["interviews"])
    return application.interviews.exists()


def available_actions(
    application: Application, *, pending: ApprovalRequest | object | None = _UNSET
) -> list[Action]:
    """Primary action first, then the secondary one, then Archive."""
    has_rounds = application.stage == Stage.INTERVIEW and _has_interviews(application)
    actions = stage_actions(application.stage, has_rounds=has_rounds)
    if Action.REQUEST_APPROVAL in actions:
        current_pending = pending_approval(application) if pending is _UNSET else pending
        if current_pending is not None:
            actions.remove(Action.REQUEST_APPROVAL)
    return actions


def _locked(application_id: UUID) -> Application:
    return Application.objects.select_for_update().get(pk=application_id)


def _require(application: Application, *allowed: Action) -> None:
    if not set(allowed) & set(available_actions(application)):
        raise StageConflict(STAGE_MOVED)


def cancel_pending_approvals(application: Application) -> None:
    ApprovalRequest.objects.filter(application=application, status=ApprovalStatus.PENDING).update(
        status=ApprovalStatus.CANCELLED, decided_at=timezone.now()
    )


def _move(application: Application, stage: str, **fields: Any) -> None:
    application.move_to(stage, **fields)
    cancel_pending_approvals(application)


def _log(application: Application, actor: User | None, kind: str, before: Snapshot) -> StageAction:
    """`record_action`, then tell the recruiter when the stage changed."""
    action = record_action(application, actor, kind, before)
    emit_stage_changed(action)
    return action


def move_forward(application: Application, actor: User | None = None) -> StageAction:
    with transaction.atomic():
        current = _locked(application.pk)
        _require(current, Action.MOVE_FORWARD)
        before = snapshot(current)
        _move(current, Stage.SCREEN)
        return _log(current, actor, Action.MOVE_FORWARD, before)


def make_offer(
    application: Application, expires_on: date | None = None, actor: User | None = None
) -> StageAction:
    """Move to Offer, with the date the offer lapses when the company gives one."""
    with transaction.atomic():
        current = _locked(application.pk)
        _require(current, Action.OFFER)
        before = snapshot(current)
        _move(current, Stage.OFFER, offer_expires_on=expires_on)
        return _log(current, actor, Action.OFFER, before)


def mark_hired(
    application: Application, start_date: date, actor: User | None = None
) -> StageAction:
    with transaction.atomic():
        current = _locked(application.pk)
        _require(current, Action.HIRE)
        before = snapshot(current)
        # Before the move, so a start date out of range leaves the stage where it was.
        create_placement(current, start_date, timezone.localdate())
        _move(current, Stage.ONBOARDED)
        return _log(current, actor, Action.HIRE, before)


def archive(
    application: Application, reason_code: str, reason: str = "", actor: User | None = None
) -> StageAction:
    """Reject with a code and, for `other` always, the words the recruiter will read.

    The returned action's `application` is the archived row.
    """
    with transaction.atomic():
        current = _locked(application.pk)
        _require(current, Action.ARCHIVE)
        before = snapshot(current)
        current.reject(reason, reason_code)
        cancel_pending_approvals(current)
        return _log(current, actor, Action.ARCHIVE, before)


def interview_summary(interview: Interview) -> str:
    starts = timezone.localtime(interview.starts_at)
    ends = timezone.localtime(interview.ends_at)
    parts = [
        f"Interview round {interview.round}",
        f"{starts:%d/%m/%Y %H:%M}–{ends:%H:%M}",
        InterviewFormat(interview.format).label,
    ]
    if interview.location:
        parts.append(interview.location)
    return " · ".join(parts)


def schedule_interview(
    application: Application,
    *,
    created_by: User,
    starts_at: datetime,
    ends_at: datetime,
    format: str,
    location: str,
) -> Interview:
    with transaction.atomic():
        current = _locked(application.pk)
        _require(current, Action.SET_INTERVIEW, Action.NEXT_INTERVIEW)
        before = snapshot(current)
        last = current.interviews.aggregate(last=Max("round"))["last"] or 0
        interview = Interview.objects.create(
            application=current,
            round=last + 1,
            starts_at=starts_at,
            ends_at=ends_at,
            format=format,
            location=location,
            created_by=created_by,
        )
        kind = Action.NEXT_INTERVIEW if last else Action.SET_INTERVIEW
        if current.stage != Stage.INTERVIEW:
            _move(current, Stage.INTERVIEW)
        post_system_message(current, interview_summary(interview))
        _log(current, created_by, kind, before)
    return interview


def request_approval(
    application: Application, *, requested_by: User, approver: User, note: str
) -> ApprovalRequest:
    with transaction.atomic():
        current = _locked(application.pk)
        waiting = _waiting(current)
        if waiting is not None:
            if not _approver_gone(waiting):
                raise StageConflict(ALREADY_PENDING)
            # Nobody can decide it any more, so it must not block the new request.
            waiting.status = ApprovalStatus.CANCELLED
            waiting.decided_at = timezone.now()
            waiting.save(update_fields=["status", "decided_at"])
        _require(current, Action.REQUEST_APPROVAL)
        try:
            with transaction.atomic():
                approval = ApprovalRequest.objects.create(
                    application=current,
                    requested_by=requested_by,
                    approver=approver,
                    stage=current.stage,
                    note=note,
                )
        except IntegrityError as error:
            raise StageConflict(ALREADY_PENDING) from error
        # Logged although the stage stays: an undo of an earlier move must not strand it.
        _log(current, requested_by, Action.REQUEST_APPROVAL, snapshot(current))
        return approval


def decide_approval(approval: ApprovalRequest, *, approve: bool, note: str) -> None:
    with transaction.atomic():
        # Same lock order as every other command: the application first, then the request.
        application = _locked(approval.application_id)
        current = ApprovalRequest.objects.select_for_update().get(pk=approval.pk)
        if current.status != ApprovalStatus.PENDING:
            raise StageConflict(ALREADY_DECIDED)
        if application.stage != current.stage or current.stage not in APPROVED_NEXT:
            raise StageConflict(STAGE_MOVED)
        before = snapshot(application)
        current.status = ApprovalStatus.APPROVED if approve else ApprovalStatus.DECLINED
        current.decision_note = note
        current.decided_at = timezone.now()
        current.save(update_fields=["status", "decision_note", "decided_at"])
        if approve:
            _move(application, APPROVED_NEXT[Stage(current.stage)])
        _log(application, current.approver, StageActionKind.DECIDE_APPROVAL, before)
