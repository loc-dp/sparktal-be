"""One emitter per notification kind this plan sends, each called from its domain hook point.

An emitter takes the domain object, picks the recipients itself, builds the payload and hands
both to `notify()`. `kinds.AUDIENCE` is the contract each emitter keeps (it is not read at run
time): a test maps every row's user to a side and checks it against `AUDIENCE[kind]`. A payload
is built once for all of an emitter's recipients, so a kind that goes to two sides carries only
keys both sides may see. A failure is logged and never reaches the caller (the `send_safely`
rule): the work runs in a savepoint, so even a database error leaves the caller's transaction
usable.
"""

import functools
import logging
from collections.abc import Callable
from datetime import date, timedelta
from typing import TYPE_CHECKING, Any

from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User, UserKind
from apps.accounts.staff import staff_users
from apps.chat.access import channel_audience
from apps.jobs.access import members_who_can_view
from apps.notifications.kinds import NotificationKind, excerpt, stage_changed_payload
from apps.notifications.services import notify

if TYPE_CHECKING:
    from apps.candidates.models import Application
    from apps.chat.models import Channel, Message
    from apps.hiring.models import Placement, StageAction
    from apps.jobs.models import Job, JobComment

logger = logging.getLogger(__name__)

# P7: a new CV or a duplicate waits three days for a decision.
NEW_CV_DUE_DAYS = 3


def safely[**P](emit: Callable[P, None]) -> Callable[P, None]:
    """Run `emit` in a savepoint; log a failure instead of raising it."""

    @functools.wraps(emit)
    def wrapper(*args: P.args, **kwargs: P.kwargs) -> None:
        try:
            with transaction.atomic():
                emit(*args, **kwargs)
        except Exception:
            logger.exception("Could not emit %s", emit.__name__)

    return wrapper


def _job_ref(job: "Job") -> dict[str, str]:
    return {"id": str(job.pk), "title": job.title}


def _application_payload(application: "Application", *, company_side: bool) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "job": _job_ref(application.job),
        "application_id": str(application.pk),
        "candidate_name": application.candidate.full_name,
    }
    if company_side:
        payload["recruiter_nickname"] = application.recruiter.nickname
    return payload


def _submission_due_on(application: "Application") -> str:
    submitted = timezone.localtime(application.submitted_at).date()
    return (submitted + timedelta(days=NEW_CV_DUE_DAYS)).isoformat()


def _assigned_recruiter_users(job: "Job") -> list[User]:
    return [
        assignment.recruiter.user
        for assignment in job.assignments.filter(left_at__isnull=True).select_related(
            "recruiter__user"
        )
    ]


@safely
def emit_new_cv(application: "Application") -> None:
    payload = {
        **_application_payload(application, company_side=True),
        "due_on": _submission_due_on(application),
    }
    notify(
        members_who_can_view(application.job),
        NotificationKind.NEW_CV,
        payload,
        dedupe_key=f"new_cv:{application.pk}",
    )


@safely
def emit_duplicate(application: "Application") -> None:
    # Only the submitter's nickname; whose candidate it first was never leaves the company page.
    payload = {
        **_application_payload(application, company_side=True),
        "due_on": _submission_due_on(application),
    }
    notify(
        members_who_can_view(application.job),
        NotificationKind.DUPLICATE,
        payload,
        dedupe_key=f"duplicate:{application.pk}",
    )


@safely
def emit_duplicate_review(application: "Application") -> None:
    notify(
        staff_users(),
        NotificationKind.DUPLICATE_REVIEW,
        _application_payload(application, company_side=True),
        dedupe_key=f"duplicate_review:{application.pk}",
    )


@safely
def emit_question(comment: "JobComment") -> None:
    """A headhunter's top-level comment, to the company people who see the job."""
    notify(
        members_who_can_view(comment.job),
        NotificationKind.QUESTION,
        {"job": _job_ref(comment.job), "excerpt": excerpt(comment.body)},
        dedupe_key=f"question:{comment.pk}",
    )


@safely
def emit_answer(comment: "JobComment") -> None:
    """The company's reply, to the headhunters assigned to the job."""
    notify(
        _assigned_recruiter_users(comment.job),
        NotificationKind.ANSWER,
        {"job": _job_ref(comment.job), "excerpt": excerpt(comment.body)},
        dedupe_key=f"answer:{comment.pk}",
    )


def _stage_dedupe_key(action: "StageAction") -> str:
    """`stage:<action_id>` when the action can be undone (the revert retracts it by that key),
    else one key per history row, so the same stage reached twice is told twice."""
    if action.revertible:
        return f"stage:{action.pk}"
    latest = action.application.history.order_by("-history_date", "-history_id").first()
    suffix = latest.history_id if latest is not None else action.pk
    return f"stage:{action.application_id}:{suffix}"


@safely
def emit_stage_changed(action: "StageAction") -> None:
    """Tell the application's headhunter where the company moved their candidate."""
    if action.from_stage == action.to_stage:
        return
    application = action.application
    notify(
        [application.recruiter.user],
        NotificationKind.STAGE_CHANGED,
        stage_changed_payload(application, side="recruiter"),
        dedupe_key=_stage_dedupe_key(action),
    )


@safely
def emit_offer_expiring(application: "Application", expires_on: date) -> None:
    notify(
        members_who_can_view(application.job),
        NotificationKind.OFFER_EXPIRING,
        {
            **_application_payload(application, company_side=True),
            "due_on": expires_on.isoformat(),
        },
        dedupe_key=f"offer_expiring:{application.pk}:{expires_on.isoformat()}",
    )


@safely
def emit_guarantee_ending(placement: "Placement", ends_on: date) -> None:
    """Both sides: the company people who see the job, and the headhunter who placed them."""
    application = placement.application
    payload = {
        "job": _job_ref(application.job),
        "application_id": str(application.pk),
        "candidate_name": application.candidate.full_name,
        "due_on": ends_on.isoformat(),
    }
    recipients = [*members_who_can_view(application.job), application.recruiter.user]
    notify(
        recipients,
        NotificationKind.GUARANTEE_ENDING,
        payload,
        dedupe_key=f"guarantee_ending:{placement.pk}",
    )


def _message_payload(message: "Message", channel: "Channel") -> dict[str, Any]:
    application = channel.application
    assert application is not None, "only candidate threads send chat notifications"
    return {
        "channel_id": str(channel.pk),
        "job": _job_ref(channel.job),
        "application_id": str(application.pk),
        "candidate_name": application.candidate.full_name,
        "excerpt": excerpt(message.body or message.attachment_name),
    }


@safely
def emit_new_message(message: "Message", channel: "Channel") -> None:
    """A person's message, to the people of the other side who may open the thread: a company
    author tells the headhunter, a headhunter tells the company people who see the job, ops
    tells both. Ops itself is never told. Unread rows of a thread collapse into one with a
    count (`collapse`), and the author is never told of their own message."""
    author = message.author
    if author is None:
        return
    recipients = [
        user
        for user in channel_audience(channel)
        if user.kind in (UserKind.COMPANY, UserKind.RECRUITER) and user.kind != author.kind
    ]
    notify(
        recipients,
        NotificationKind.NEW_MESSAGE,
        _message_payload(message, channel),
        dedupe_key=f"message:{channel.pk}",
        collapse=True,
    )


@safely
def emit_mention(message: "Message", channel: "Channel") -> None:
    """Each company person the message names, but not the author, once per message."""
    payload = _message_payload(message, channel)
    for user in message.mentions.exclude(pk=message.author_id):
        notify(
            [user],
            NotificationKind.MENTION,
            payload,
            dedupe_key=f"mention:{message.pk}:{user.pk}",
        )
