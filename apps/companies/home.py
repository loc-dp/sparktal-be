from datetime import date
from typing import Any

from django.db.models import Count, F
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.stages import STAGE_ORDER, waiting_new
from apps.hiring.queues import (
    guarantee_focus,
    job_stage_counts,
    jobs_needing_you,
    partner_counts,
    recruiter_roster,
    stage_notes,
)
from apps.jobs.access import job_permissions, jobs_visible_to
from apps.jobs.comments import unanswered_counts
from apps.jobs.models import (
    ChangeKind,
    ChangeStatus,
    Job,
    JobChangeRequest,
    JobStatus,
)
from apps.jobs.proposals import change_requests_visible_to, is_admin
from apps.jobs.queries import annotate_guarantee, annotate_job_metrics, guarantee_of

MAX_ACTIONS = 5
PIPELINE_STAGES = [*STAGE_ORDER, Stage.REJECTED]
JOB_STATUSES = list(JobStatus)
# The row's second line names the job, so the first says what was proposed for it.
PROPOSAL_TITLES = {
    ChangeKind.EDIT: "{name} proposed changes to this job",
    ChangeKind.CLOSE: "{name} proposed closing this job",
    ChangeKind.REOPEN: "{name} proposed reopening this job",
    ChangeKind.DELETE: "{name} proposed deleting this job",
}


def job_counts(user: User) -> dict[str, int]:
    counts: dict[str, int] = {str(status): 0 for status in JOB_STATUSES}
    for row in jobs_visible_to(user).values("status").annotate(total=Count("id")):
        counts[row["status"]] = row["total"]
    return counts


def pipeline_counts(user: User) -> dict[str, int]:
    counts: dict[str, int] = {str(stage): 0 for stage in PIPELINE_STAGES}
    # "new" leaves out a duplicate under Sparktal review (ruling R24).
    rows = (
        Application.objects.filter(job__in=jobs_visible_to(user))
        .exclude(stage=Stage.NEW, duplicate_review_requested_at__isnull=False)
        .values("stage")
        .annotate(total=Count("id"))
    )
    for row in rows:
        if row["stage"] in counts:
            counts[row["stage"]] = row["total"]
    return counts


def active_jobs(user: User, today: date) -> list[dict[str, Any]]:
    queryset = annotate_guarantee(
        annotate_job_metrics(jobs_visible_to(user).filter(status=JobStatus.ACTIVE)), today
    ).order_by(F("new_count").desc(), F("cv_count").desc(), "title")
    # Counted from the plain visible set: `queryset` carries the metric annotations.
    unanswered = unanswered_counts(jobs_visible_to(user).filter(status=JobStatus.ACTIVE))
    jobs = list(queryset)
    stages = job_stage_counts(job.pk for job in jobs)
    partners = partner_counts(job.pk for job in jobs)
    needing = jobs_needing_you(user, timezone.now())
    return [
        {
            "id": str(job.pk),
            "title": job.title,
            "current_stage": _stage_of(job),
            "days_open": getattr(job, "days_open", 0) or 0,
            "cv_count": getattr(job, "cv_count", 0) or 0,
            "new_count": getattr(job, "new_count", 0) or 0,
            "unanswered_questions": unanswered.get(job.pk, 0),
            "stage_counts": stages[job.pk],
            "recruiter_count": partners.get(job.pk, 0),
            "needs_you": job.pk in needing,
            "guarantee": guarantee_of(job, today),
        }
        for job in jobs
    ]


def _stage_of(job: Job) -> str | None:
    rank = getattr(job, "stage_rank", None)
    if rank is None or rank < 0:
        return None
    return str(STAGE_ORDER[rank])


def _review_detail(count: int) -> str:
    return f"{count} new CV{'s' if count > 1 else ''} to review"


def actions(user: User) -> list[dict[str, Any]]:
    visible = jobs_visible_to(user)
    # Whoever may post it is asked to; the creator who may not is told who is holding it.
    submitted = [
        {
            "kind": "job_submitted",
            "title": job.title,
            "detail": "Waiting for you to post" if can_post else "Waiting for your company admin",
            "href": f"/jobs/{job.pk}/edit" if can_post else f"/jobs/{job.pk}",
        }
        for job in visible.filter(status=JobStatus.SUBMITTED).order_by("-created_at")
        for can_post in [job_permissions(user, job).post]
    ]
    proposals: list[JobChangeRequest] = (
        list(
            change_requests_visible_to(user)
            .filter(status=ChangeStatus.PENDING)
            .select_related("requested_by", "job")
            .order_by("created_at")
        )
        if is_admin(user)
        else []
    )
    changes = [
        {
            "kind": "change_request",
            "proposal_kind": proposal.kind,
            "proposed_by": proposal.requested_by.full_name or proposal.requested_by.email,
            "title": PROPOSAL_TITLES[ChangeKind(proposal.kind)].format(
                name=proposal.requested_by.full_name or proposal.requested_by.email
            ),
            "detail": proposal.job.title,
            "href": f"/jobs/{proposal.job_id}",
        }
        for proposal in proposals
    ]
    waiting = [
        {
            "kind": "job_pending",
            "title": job.title,
            "detail": "Waiting for Sparktal",
            "href": f"/jobs/{job.pk}",
        }
        for job in visible.filter(status=JobStatus.PENDING).order_by("-created_at")
    ]
    busy = (
        visible.filter(status=JobStatus.ACTIVE)
        .annotate(new_count=Count("applications", filter=waiting_new("applications__")))
        .filter(new_count__gt=0)
        .order_by(F("new_count").desc(), "title")
    )
    reviews = [
        {
            "kind": "new_applicants",
            "title": job.title,
            "detail": _review_detail(getattr(job, "new_count", 0)),
            "href": f"/jobs/{job.pk}/applicants",
        }
        for job in busy
    ]
    return [*submitted, *changes, *waiting, *reviews][:MAX_ACTIONS]


def home_payload(user: User, today: date | None = None) -> dict[str, Any]:
    today = today or timezone.localdate()
    visible = jobs_visible_to(user)
    return {
        "jobs": job_counts(user),
        "pipeline": pipeline_counts(user),
        "stage_notes": stage_notes(visible, today),
        "recruiters": recruiter_roster(visible),
        "guarantee_focus": guarantee_focus(visible, today),
        "active_jobs": active_jobs(user, today),
        "actions": actions(user),
    }
