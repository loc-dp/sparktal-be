"""The board of one job: every application on it and a lane for every headhunter (P5, P6)."""

from typing import Any

from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.hiring.duplicates import duplicate_owner, visible_first_jobs
from apps.hiring.models import Interview
from apps.hiring.workflow import Action, stage_actions
from apps.jobs.access import jobs_visible_to
from apps.jobs.models import Job, JobAssignment

PIPELINE_CAP = 1000
# The board has its own buttons for these two (ruling P5): rejecting happens in the deck, and
# asking for approval on the candidate page.
NOT_ON_THE_BOARD = frozenset({Action.ARCHIVE, Action.REQUEST_APPROVAL})


def pipeline_payload(user: User, job: Job) -> dict[str, Any]:
    """Every application of `job` and every headhunter on it, for the board (rulings P5, P6)."""
    now = timezone.now()
    applications = list(
        Application.objects.filter(job=job)
        .select_related("candidate", "recruiter", "duplicate_of__recruiter", "duplicate_of__job")
        .order_by("-submitted_at", "-id")[:PIPELINE_CAP]
    )
    rounds = Interview.objects.filter(application__job=job)
    has_rounds = set(rounds.values_list("application_id", flat=True))
    upcoming = set(rounds.filter(starts_at__gte=now).values_list("application_id", flat=True))
    visible_job_ids = visible_first_jobs(user, applications)
    # Only copies on jobs the caller sees: a hidden job's copy must not show on this card.
    first_submissions = set(
        Application.objects.filter(
            duplicate_of__job=job,
            job__company_id=job.company_id,
            job__in=jobs_visible_to(user),
        )
        .values_list("duplicate_of_id", flat=True)
        .distinct()
    )
    lanes = (
        JobAssignment.objects.filter(job=job, left_at__isnull=True)
        .select_related("recruiter")
        .order_by("recruiter__nickname", "pk")
    )
    recruiters = [
        {"id": lane.recruiter_id, "nickname": lane.recruiter.nickname, "current": True}
        for lane in lanes
    ]
    # A card whose headhunter left the job (or never had an assignment) still needs its lane.
    listed = {lane["id"] for lane in recruiters}
    former = {
        application.recruiter_id: application.recruiter.nickname
        for application in applications
        if application.recruiter_id not in listed
    }
    recruiters += [
        {"id": recruiter_id, "nickname": nickname, "current": False}
        for recruiter_id, nickname in sorted(former.items(), key=lambda item: (item[1], item[0]))
    ]
    return {
        "recruiters": recruiters,
        "applications": [
            {
                "id": application.pk,
                "candidate": {"full_name": application.candidate.full_name},
                "recruiter": {
                    "id": application.recruiter_id,
                    "nickname": application.recruiter.nickname,
                },
                "stage": application.stage,
                "stage_changed_at": application.stage_changed_at,
                "submitted_at": application.submitted_at,
                "is_duplicate": application.is_duplicate,
                "duplicate_owner": duplicate_owner(
                    application, user, visible_job_ids=visible_job_ids
                ),
                "is_first_submitter": application.pk in first_submissions,
                "duplicate_review_requested_at": application.duplicate_review_requested_at,
                "rejected_reason_code": application.rejected_reason_code,
                "rejected_reason": application.rejected_reason,
                "offer_expires_on": (
                    application.offer_expires_on if application.stage == Stage.OFFER else None
                ),
                "has_upcoming_interview": application.pk in upcoming,
                "actions": [
                    action
                    for action in stage_actions(
                        application.stage, has_rounds=application.pk in has_rounds
                    )
                    if action not in NOT_ON_THE_BOARD
                ],
            }
            for application in applications
        ],
    }
