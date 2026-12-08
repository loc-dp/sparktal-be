"""What is waiting on the company: the review queue and the "Cần bạn quyết" queue (rulings P1, P7).

Both queues, the home stage notes and a job's `needs_you` flag are built from the same few
querysets below, so a number on home never disagrees with the rows it counts. Everything is
scoped by `jobs_visible_to`.
"""

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime, timedelta
from typing import Any
from uuid import UUID

from django.db import models
from django.db.models import Count, Exists, Min, OuterRef, Q, QuerySet
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.stages import waiting_new
from apps.companies.access import membership_of
from apps.hiring.cv import cv_kind
from apps.hiring.duplicates import duplicate_owner
from apps.hiring.models import ApprovalRequest, ApprovalStatus, Interview, Placement
from apps.hiring.placements import PlacementStatus, filter_by_status, guarantee_ends_on
from apps.jobs.access import jobs_visible_to
from apps.jobs.comments import unanswered_comments
from apps.jobs.models import Job, JobAssignment, JobComment, JobStatus
from apps.recruiters.models import RecruiterProfile

REVIEW_QUEUE_CAP = 200
QUEUE_CAP = 50
# Days a decision may wait before its row is late (ruling P7).
CV_DAYS = 3
INTERVIEW_DAYS = 3
OFFER_DAYS = 7
QUESTION_DAYS = 2
APPROVAL_DAYS = 2
WEEK_DAYS = 7


class QueueKind(models.TextChoices):
    DUPLICATE = "duplicate", "Duplicate"
    NEW_CV = "new_cv", "New CV"
    INTERVIEW_UNSCHEDULED = "interview_unscheduled", "Interview to schedule"
    OFFER = "offer", "Offer"
    QUESTION = "question", "Question"
    APPROVAL = "approval", "Approval"


QUEUE_KINDS = QueueKind.choices
QUEUE_GROUPS = [("late", "Late"), ("today", "Today"), ("week", "This week"), ("later", "Later")]


# --- the querysets both queues and the home counts share -------------------------------------


def new_applications(jobs: QuerySet[Job]) -> QuerySet[Application]:
    """The new CVs the company has to decide; a duplicate Sparktal is looking at is not theirs."""
    return Application.objects.filter(waiting_new(), job__in=jobs)


def unscheduled_interviews(jobs: QuerySet[Job], now: datetime) -> QuerySet[Application]:
    """In Interview with no round still to come."""
    upcoming = Interview.objects.filter(application=OuterRef("pk"), starts_at__gte=now)
    return Application.objects.filter(job__in=jobs, stage=Stage.INTERVIEW).filter(~Exists(upcoming))


def offers(jobs: QuerySet[Job]) -> QuerySet[Application]:
    return Application.objects.filter(job__in=jobs, stage=Stage.OFFER)


def unanswered_questions(jobs: QuerySet[Job]) -> QuerySet[JobComment]:
    """Unanswered headhunter comments on a live job: a closed one takes no answer."""
    return unanswered_comments(jobs.filter(status=JobStatus.ACTIVE))


def waiting_approvals(user: User) -> QuerySet[ApprovalRequest]:
    """Requests waiting for `user`'s decision, oldest first.

    Only on jobs the approver still sees: one lost is stale (`workflow._approver_gone`).
    """
    return ApprovalRequest.objects.filter(
        approver=user,
        status=ApprovalStatus.PENDING,
        application__job__in=jobs_visible_to(user),
    ).order_by("created_at")


def jobs_needing_you(user: User, now: datetime) -> set[UUID]:
    """The jobs with at least one row in `company_queue`, without building the rows."""
    jobs = jobs_visible_to(user)
    found: set[UUID] = set()
    for applications in (
        new_applications(jobs),
        unscheduled_interviews(jobs, now),
        offers(jobs),
    ):
        found.update(applications.values_list("job_id", flat=True).distinct())
    found.update(unanswered_questions(jobs).values_list("job_id", flat=True).distinct())
    found.update(waiting_approvals(user).values_list("application__job_id", flat=True))
    return found


# --- small helpers ---------------------------------------------------------------------------


def _day(moment: datetime) -> date:
    return timezone.localtime(moment).date()


def _group(due_on: date, today: date) -> str:
    if due_on < today:
        return "late"
    if due_on == today:
        return "today"
    if due_on <= today + timedelta(days=WEEK_DAYS):
        return "week"
    return "later"


def requester_name(approval: ApprovalRequest) -> str:
    """Who asked for the approval; a teammate since removed reads as a former one."""
    return approval.requested_by.full_name if approval.requested_by else "A former teammate"


def _job_ref(job: Job) -> dict[str, Any]:
    return {"id": job.pk, "title": job.title}


# --- the review queue ------------------------------------------------------------------------


def _recruiter_since(recruiter_ids: set[UUID], company_id: UUID) -> dict[UUID, date]:
    """The day each headhunter first took a job of this company."""
    rows = (
        JobAssignment.objects.filter(recruiter_id__in=recruiter_ids, job__company_id=company_id)
        .values("recruiter_id")
        .annotate(first=Min("joined_at"))
    )
    return {row["recruiter_id"]: _day(row["first"]) for row in rows}


def _recruiter_stats(
    recruiter_ids: set[UUID], job_ids: set[UUID], jobs: QuerySet[Job]
) -> tuple[dict[UUID, dict[str, int]], dict[tuple[UUID, UUID], int]]:
    """Per headhunter: those in play and hired on the caller's jobs; per (headhunter, job): CVs."""
    pool = Application.objects.filter(recruiter_id__in=recruiter_ids)
    overall: dict[UUID, dict[str, int]] = {
        row["recruiter_id"]: {"interviewing": row["interviewing"], "hired": row["hired"]}
        for row in pool.filter(job__in=jobs)
        .values("recruiter_id")
        .annotate(
            interviewing=Count("pk", filter=Q(stage=Stage.INTERVIEW)),
            hired=Count("pk", filter=Q(stage=Stage.ONBOARDED)),
        )
    }
    per_job = {
        (row["recruiter_id"], row["job_id"]): row["total"]
        for row in pool.filter(job_id__in=job_ids)
        .values("recruiter_id", "job_id")
        .annotate(total=Count("pk"))
    }
    return overall, per_job


def review_queue(user: User, job: Job | None = None, order: str = "oldest") -> list[dict[str, Any]]:
    """Every new CV on a job `user` sees, as one deck, oldest first unless `order` is "newest".

    Capped at `REVIEW_QUEUE_CAP`. A duplicate already sent to Sparktal for a second look is not
    in it. `job` narrows the deck to one job (ruling P1).
    """
    membership = membership_of(user)
    if membership is None:
        return []
    jobs = jobs_visible_to(user)
    if job is not None:
        jobs = jobs.filter(pk=job.pk)
    ordering = ("-submitted_at", "-id") if order == "newest" else ("submitted_at", "id")
    applications = list(
        new_applications(jobs)
        .select_related(
            "job", "candidate", "recruiter", "duplicate_of__recruiter", "duplicate_of__job"
        )
        .order_by(*ordering)[:REVIEW_QUEUE_CAP]
    )
    if not applications:
        return []
    recruiter_ids = {application.recruiter_id for application in applications}
    job_ids = {application.job_id for application in applications}
    since = _recruiter_since(recruiter_ids, membership.company_id)
    overall, per_job = _recruiter_stats(recruiter_ids, job_ids, jobs_visible_to(user))
    visible_job_ids = set(jobs_visible_to(user).values_list("pk", flat=True))
    return [
        {
            "id": application.pk,
            "job": _job_ref(application.job),
            "candidate": {
                "full_name": application.candidate.full_name,
                "current_title": application.candidate.current_title,
                "location": application.candidate.location,
                "years_experience": application.candidate.years_experience,
                "expected_salary": application.candidate.expected_salary,
            },
            "recruiter": {
                "id": application.recruiter_id,
                "nickname": application.recruiter.nickname,
                "since": since.get(application.recruiter_id),
            },
            "submitted_at": application.submitted_at,
            "is_duplicate": application.is_duplicate,
            "duplicate_owner": duplicate_owner(application, user, visible_job_ids=visible_job_ids),
            "cv_filename": application.cv_filename,
            "cv_kind": cv_kind(application.cv_filename),
            "recruiter_stats": {
                "job_cv_count": per_job.get((application.recruiter_id, application.job_id), 0),
                "interviewing": overall.get(application.recruiter_id, {}).get("interviewing", 0),
                "hired_at_company": overall.get(application.recruiter_id, {}).get("hired", 0),
            },
        }
        for application in applications
    ]


def review_count(user: User) -> int:
    return new_applications(jobs_visible_to(user)).count()


# --- "Cần bạn quyết" -------------------------------------------------------------------------


def _row(
    kind: str,
    ident: UUID,
    job: Job,
    *,
    since: datetime,
    due_on: date,
    today: date,
    application: Application | None = None,
    recruiter_nickname: str | None = None,
    **detail: Any,
) -> dict[str, Any]:
    return {
        "kind": kind,
        "key": f"{kind}:{ident}",
        "job": _job_ref(job),
        "application_id": application.pk if application else None,
        "candidate_name": application.candidate.full_name if application else None,
        "recruiter_nickname": recruiter_nickname,
        "since": since,
        "due_on": due_on,
        "group": _group(due_on, today),
        "detail": {
            "duplicate_owner": None,
            "offer_expires_on": None,
            "question": None,
            "approval": None,
            **detail,
        },
    }


def partner_counts(job_ids: Iterable[UUID]) -> dict[UUID, int]:
    rows = (
        JobAssignment.objects.filter(job_id__in=job_ids, left_at__isnull=True)
        .values("job_id")
        .annotate(total=Count("pk"))
    )
    return {row["job_id"]: row["total"] for row in rows}


def company_queue(user: User, today: date, job: Job | None = None) -> list[dict[str, Any]]:
    """What is waiting on `user`, most overdue first: at most `QUEUE_CAP` rows (ruling P7).
    `job` narrows it to that job's rows (its overview), cut at the cap after the narrowing.

    Each source is cut at the cap in its own due order before the merge, so the top rows
    are exact without loading every candidate of a busy company.
    """
    jobs = jobs_visible_to(user)
    if job is not None:
        jobs = jobs.filter(pk=job.pk)
    now = timezone.now()
    visible_job_ids = set(jobs_visible_to(user).values_list("pk", flat=True))
    rows: list[dict[str, Any]] = []

    new = (
        new_applications(jobs)
        .select_related(
            "job", "candidate", "recruiter", "duplicate_of__recruiter", "duplicate_of__job"
        )
        .order_by("submitted_at", "id")[:QUEUE_CAP]
    )
    for application in new:
        kind = QueueKind.DUPLICATE if application.is_duplicate else QueueKind.NEW_CV
        owner = (
            duplicate_owner(application, user, visible_job_ids=visible_job_ids)
            if application.is_duplicate
            else None
        )
        rows.append(
            _row(
                kind,
                application.pk,
                application.job,
                application=application,
                recruiter_nickname=application.recruiter.nickname,
                since=application.submitted_at,
                due_on=_day(application.submitted_at) + timedelta(days=CV_DAYS),
                today=today,
                duplicate_owner=owner,
            )
        )

    interviews = (
        unscheduled_interviews(jobs, now)
        .select_related("job", "candidate", "recruiter")
        .order_by("stage_changed_at", "id")[:QUEUE_CAP]
    )
    for application in interviews:
        rows.append(
            _row(
                QueueKind.INTERVIEW_UNSCHEDULED,
                application.pk,
                application.job,
                application=application,
                recruiter_nickname=application.recruiter.nickname,
                since=application.stage_changed_at,
                due_on=_day(application.stage_changed_at) + timedelta(days=INTERVIEW_DAYS),
                today=today,
            )
        )

    # The deadline is not monotonic in the stage date, so offers are merged whole; a company has
    # few at once.
    for application in offers(jobs).select_related("job", "candidate", "recruiter"):
        rows.append(
            _row(
                QueueKind.OFFER,
                application.pk,
                application.job,
                application=application,
                recruiter_nickname=application.recruiter.nickname,
                since=application.stage_changed_at,
                due_on=application.offer_expires_on
                or _day(application.stage_changed_at) + timedelta(days=OFFER_DAYS),
                today=today,
                offer_expires_on=application.offer_expires_on,
            )
        )

    questions = list(
        unanswered_questions(jobs)
        .select_related("job", "author__recruiter")
        .order_by("created_at", "id")[:QUEUE_CAP]
    )
    partners = partner_counts({comment.job_id for comment in questions})
    for comment in questions:
        profile = getattr(comment.author, "recruiter", None)
        nickname = str(profile.nickname) if profile is not None else None
        rows.append(
            _row(
                QueueKind.QUESTION,
                comment.pk,
                comment.job,
                recruiter_nickname=nickname,
                since=comment.created_at,
                due_on=_day(comment.created_at) + timedelta(days=QUESTION_DAYS),
                today=today,
                question={
                    "id": comment.pk,
                    "body": comment.body,
                    "asker_nickname": nickname,
                    "partner_count": partners.get(comment.job_id, 0),
                },
            )
        )

    waiting = waiting_approvals(user)
    if job is not None:
        waiting = waiting.filter(application__job=job)
    approvals = waiting.select_related(
        "application__job", "application__candidate", "application__recruiter", "requested_by"
    )[:QUEUE_CAP]
    for approval in approvals:
        application = approval.application
        rows.append(
            _row(
                QueueKind.APPROVAL,
                approval.pk,
                application.job,
                application=application,
                recruiter_nickname=application.recruiter.nickname,
                since=approval.created_at,
                due_on=_day(approval.created_at) + timedelta(days=APPROVAL_DAYS),
                today=today,
                approval={"id": approval.pk, "requested_by_name": requester_name(approval)},
            )
        )

    rows.sort(key=lambda row: (row["due_on"], row["since"]))
    return rows[:QUEUE_CAP]


# --- the home stage strip ---------------------------------------------------------------------


def stage_notes(jobs: QuerySet[Job], today: date) -> dict[str, Any]:
    """The small print under each stage of the strip, for any set of jobs (home, one job)."""
    now = timezone.now()
    shortlisted = (
        Application.objects.filter(job__in=jobs, stage=Stage.SHORTLISTED)
        .values("recruiter_id")
        .distinct()
        .count()
    )
    oldest_screen = Application.objects.filter(job__in=jobs, stage=Stage.SCREEN).aggregate(
        oldest=Min("stage_changed_at")
    )["oldest"]
    nearest_offer = offers(jobs).aggregate(nearest=Min("offer_expires_on"))["nearest"]
    in_guarantee = filter_by_status(
        Placement.objects.filter(application__job__in=jobs), PlacementStatus.IN_GUARANTEE, today
    ).count()
    return {
        "shortlisted_recruiters": shortlisted,
        "screen_longest_days": (
            None if oldest_screen is None else max(0, (today - _day(oldest_screen)).days)
        ),
        "interview_unscheduled": unscheduled_interviews(jobs, now).count(),
        "offer_nearest_expiry": nearest_offer,
        "onboarded_in_guarantee": in_guarantee,
    }


def guarantee_focus(jobs: QuerySet[Job], today: date) -> dict[str, Any] | None:
    """The placement still in its guarantee that ends soonest."""
    placement = (
        filter_by_status(
            Placement.objects.filter(application__job__in=jobs),
            PlacementStatus.IN_GUARANTEE,
            today,
        )
        .select_related("application__job", "application__candidate")
        .order_by("ends_on", "start_date", "pk")  # type: ignore[misc]
        .first()
    )
    if placement is None:
        return None
    return {
        "candidate_name": placement.application.candidate.full_name,
        "job_title": placement.application.job.title,
        "start_date": placement.start_date,
        "guarantee_days": placement.guarantee_days,
        "guarantee_ends_on": guarantee_ends_on(placement),
        "days_elapsed": (today - placement.start_date).days,
    }


def recruiter_roster(jobs: QuerySet[Job]) -> list[dict[str, Any]]:
    """The headhunters now assigned to `jobs`, with what each has in play there."""
    assigned = {
        row["recruiter_id"]: row["jobs"]
        for row in JobAssignment.objects.filter(job__in=jobs, left_at__isnull=True)
        .values("recruiter_id")
        .annotate(jobs=Count("job_id", distinct=True))
    }
    if not assigned:
        return []
    counts: dict[UUID, dict[str, Any]] = {
        row["recruiter_id"]: dict(row)
        for row in Application.objects.filter(job__in=jobs, recruiter_id__in=assigned)
        .values("recruiter_id")
        .annotate(
            cvs=Count("pk"),
            interviewing=Count("pk", filter=Q(stage=Stage.INTERVIEW)),
            offers=Count("pk", filter=Q(stage=Stage.OFFER)),
        )
    }
    nicknames = dict(RecruiterProfile.objects.filter(pk__in=assigned).values_list("pk", "nickname"))
    roster = [
        {
            "id": recruiter_id,
            "nickname": nicknames[recruiter_id],
            "job_count": job_count,
            "cv_count": counts.get(recruiter_id, {}).get("cvs", 0),
            "interviewing": counts.get(recruiter_id, {}).get("interviewing", 0),
            "offers": counts.get(recruiter_id, {}).get("offers", 0),
        }
        for recruiter_id, job_count in assigned.items()
    ]
    roster.sort(key=lambda row: (-row["cv_count"], row["nickname"]))
    return roster


def job_stage_counts(job_ids: Iterable[UUID]) -> dict[UUID, dict[str, int]]:
    """Per job, applications in each of the 7 stages (zero where none); "new" leaves out a
    duplicate under Sparktal review (ruling R24)."""
    counts: dict[UUID, dict[str, int]] = defaultdict(lambda: {str(stage): 0 for stage in Stage})
    rows = (
        Application.objects.filter(job_id__in=job_ids)
        .exclude(stage=Stage.NEW, duplicate_review_requested_at__isnull=False)
        .values("job_id", "stage")
        .annotate(total=Count("pk"))
    )
    for row in rows:
        counts[row["job_id"]][row["stage"]] = row["total"]
    return counts
