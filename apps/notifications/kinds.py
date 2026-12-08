"""Every kind of notification, who may receive it, and what its payload may carry.

A payload carries only ids, names and dates the receiving side can already see, and never an
amount (bounty, commission, fee). Keys, by name:

- `job`: `{id, title}`
- `application_id`
- `candidate_name`
- `recruiter_nickname`: company and staff rows only. A recruiter never gets it, and nobody ever
  gets the name of the agency that owns a duplicate.
- `stage`: the stage the application is in now
- `due_on`: an ISO date
- `channel_id`
- `excerpt`: at most `EXCERPT_MAX` characters of a message or question (see `excerpt()`)
- `count`: how many events one collapsed row stands for

Payload keys by kind, exactly as the emitters build them:

- `new_cv`, `duplicate`: `job`, `application_id`, `candidate_name`, `recruiter_nickname`,
  `due_on` (the submission date plus 3 days); company rows only
- `duplicate_review`: `job`, `application_id`, `candidate_name`, `recruiter_nickname`; staff
  rows only, with no `due_on`
- `question`, `answer`: `job` and `excerpt` only (a job comment belongs to no application)
- `new_message`, `mention`: `channel_id`, `job`, `application_id`, `candidate_name`, `excerpt`
  (the body, or the attachment name when there is no text). `new_message` also carries `count`
  (it collapses per channel); neither carries the sender's name or a nickname.
- `stage_changed`: see `stage_changed_payload()`
- `offer_expiring`: `job`, `application_id`, `candidate_name`, `recruiter_nickname`, `due_on`
  (the offer deadline); company rows only
- `guarantee_ending`: `job`, `application_id`, `candidate_name`, `due_on` (the end of the cam
  kết), the same for both sides
- `assigned`, `job_waiting`: `job`
- `payout_paid`, `payout_due`, `left_during_guarantee`: `job`, `application_id`, `candidate_name`
- `company_signed_up`: `company_name`
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Literal

from django.db import models

if TYPE_CHECKING:
    from apps.candidates.models import Application

EXCERPT_MAX = 140

Side = Literal["company", "recruiter", "staff"]


class NotificationKind(models.TextChoices):
    NEW_CV = "new_cv", "New CV"
    DUPLICATE = "duplicate", "Duplicate"
    QUESTION = "question", "Question"
    ANSWER = "answer", "Answer"
    NEW_MESSAGE = "new_message", "New message"
    MENTION = "mention", "Mention"
    STAGE_CHANGED = "stage_changed", "Stage changed"
    OFFER_EXPIRING = "offer_expiring", "Offer expiring"
    GUARANTEE_ENDING = "guarantee_ending", "Guarantee ending"
    DUPLICATE_REVIEW = "duplicate_review", "Duplicate review"
    ASSIGNED = "assigned", "Assigned"
    PAYOUT_PAID = "payout_paid", "Payout paid"
    JOB_WAITING = "job_waiting", "Job waiting"
    PAYOUT_DUE = "payout_due", "Payout due"
    LEFT_DURING_GUARANTEE = "left_during_guarantee", "Left during guarantee"
    COMPANY_SIGNED_UP = "company_signed_up", "Company signed up"


# The sides a kind is written for. An emitter picks its recipients from these sides, and builds
# the payload for the side of each recipient.
AUDIENCE: dict[str, frozenset[Side]] = {
    NotificationKind.NEW_CV: frozenset({"company"}),
    NotificationKind.DUPLICATE: frozenset({"company"}),
    NotificationKind.QUESTION: frozenset({"company"}),
    NotificationKind.ANSWER: frozenset({"recruiter"}),
    NotificationKind.NEW_MESSAGE: frozenset({"company", "recruiter"}),
    NotificationKind.MENTION: frozenset({"company", "recruiter"}),
    NotificationKind.STAGE_CHANGED: frozenset({"company", "recruiter"}),
    NotificationKind.OFFER_EXPIRING: frozenset({"company"}),
    NotificationKind.GUARANTEE_ENDING: frozenset({"company", "recruiter"}),
    NotificationKind.DUPLICATE_REVIEW: frozenset({"staff"}),
    NotificationKind.ASSIGNED: frozenset({"recruiter"}),
    NotificationKind.PAYOUT_PAID: frozenset({"recruiter"}),
    NotificationKind.JOB_WAITING: frozenset({"staff"}),
    NotificationKind.PAYOUT_DUE: frozenset({"staff"}),
    NotificationKind.LEFT_DURING_GUARANTEE: frozenset({"staff"}),
    NotificationKind.COMPANY_SIGNED_UP: frozenset({"staff"}),
}


def excerpt(text: str) -> str:
    """`text` on one line, cut to `EXCERPT_MAX` characters with an ellipsis."""
    flat = " ".join(text.split())
    if len(flat) <= EXCERPT_MAX:
        return flat
    return flat[: EXCERPT_MAX - 1].rstrip() + "…"


def stage_changed_payload(
    application: Application, *, side: Literal["company", "recruiter"]
) -> dict[str, Any]:
    """The payload of a `stage_changed` row for a reader on `side`. Only the company side gets
    the headhunter's nickname."""
    payload: dict[str, Any] = {
        "job": {"id": str(application.job_id), "title": application.job.title},
        "application_id": str(application.pk),
        "candidate_name": application.candidate.full_name,
        "stage": application.stage,
    }
    if side == "company":
        payload["recruiter_nickname"] = application.recruiter.nickname
    return payload
