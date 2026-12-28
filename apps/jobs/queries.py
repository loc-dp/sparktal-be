"""Derived numbers for the My jobs tables, the company's and the headhunter's, in SQL."""

from datetime import date
from typing import TYPE_CHECKING, Any

from django.db.models import (
    Case,
    Count,
    DateField,
    DurationField,
    Exists,
    ExpressionWrapper,
    F,
    IntegerField,
    Max,
    Min,
    OuterRef,
    Q,
    QuerySet,
    Subquery,
    Value,
    When,
)
from django.db.models.functions import Coalesce, Extract, Now

from apps.candidates.models import Stage
from apps.candidates.stages import stage_rank_case, waiting_new
from apps.hiring.models import Placement
from apps.hiring.placements import PlacementStatus, days_left, filter_by_status
from apps.jobs.comments import all_unanswered_comments
from apps.jobs.models import Job, JobAssignment, JobStatus

if TYPE_CHECKING:
    from apps.recruiters.models import RecruiterProfile


def _days(expression: Any) -> Any:
    """Whole days out of a duration; Postgres gives the epoch in seconds."""
    return ExpressionWrapper(
        Extract(ExpressionWrapper(expression, output_field=DurationField()), "epoch") / 86400,
        output_field=IntegerField(),
    )


def stage_count_name(stage: str) -> str:
    """The annotation that holds how many applications a job has in `stage`."""
    return f"stage_count_{stage}"


def _unanswered_on_live_job() -> Any:
    """How many unanswered headhunter questions the outer job has; a closed job takes no answer
    (the same rule as `queues.unanswered_questions`)."""
    counted = (
        all_unanswered_comments()
        .filter(job=OuterRef("pk"), job__status=JobStatus.ACTIVE)
        .order_by()
        .values("job")
        .annotate(total=Count("pk"))
        .values("total")
    )
    return Coalesce(Subquery(counted), 0)


def annotate_job_metrics(queryset: QuerySet[Job]) -> QuerySet[Job]:
    """The My jobs numbers; `attention` is the new CVs still waiting on the company plus the
    questions nobody answered."""
    opened_at = Coalesce("published_at", "created_at")
    closed_or_now = Coalesce("closed_at", Now())
    # "new" counts only the CVs still waiting on the company (ruling R24).
    per_stage = {
        stage_count_name(stage): Count(
            "applications",
            filter=waiting_new("applications__")
            if stage == Stage.NEW
            else Q(applications__stage=stage),
            distinct=True,
        )
        for stage in Stage.values
    }

    return queryset.annotate(
        cv_count=Count("applications", distinct=True),
        new_count=Count("applications", filter=waiting_new("applications__"), distinct=True),
        unanswered_questions=_unanswered_on_live_job(),
        **per_stage,
        stage_rank=Max(stage_rank_case()),
        days_open=_days(closed_or_now - opened_at),
        first_onboarded_at=Min(
            Case(
                When(applications__stage="onboarded", then=F("applications__stage_changed_at")),
                default=Value(None),
            )
        ),
    ).annotate(
        days_to_onboard=_days(F("first_onboarded_at") - opened_at),
        attention=ExpressionWrapper(
            F("new_count") + F("unanswered_questions"), output_field=IntegerField()
        ),
    )


def annotate_guarantee(queryset: QuerySet[Job], today: date) -> QuerySet[Job]:
    """Add the placement on each job that is in its cam kết and ends soonest, as two
    annotations in the same query (no lookup per row); read them with `guarantee_of`."""
    soonest = filter_by_status(
        Placement.objects.filter(application__job=OuterRef("pk")),
        PlacementStatus.IN_GUARANTEE,
        today,
    ).order_by("ends_on", "start_date", "pk")  # type: ignore[misc]
    return queryset.annotate(
        guarantee_candidate_name=Subquery(soonest.values("application__candidate__full_name")[:1]),
        guarantee_ends_on=Subquery(
            soonest.values("ends_on")[:1],  # type: ignore[misc]
            output_field=DateField(),
        ),
    )


def guarantee_of(job: Job, today: date) -> dict[str, Any] | None:
    """The `annotate_guarantee` annotations as `{candidate_name, days_left, ends_on}`, or None.
    `days_left` is the hires screen's count (`placements.days_left`). Raises ValueError when
    the annotations are missing, so a forgotten `annotate_guarantee` fails loudly."""
    if "guarantee_ends_on" not in vars(job):
        raise ValueError("guarantee_of needs a job from a queryset passed to annotate_guarantee")
    ends_on: date | None = job.guarantee_ends_on  # type: ignore[attr-defined]
    if ends_on is None:
        return None
    return {
        "candidate_name": job.guarantee_candidate_name,  # type: ignore[attr-defined]
        "days_left": days_left(ends_on, today),
        "ends_on": ends_on,
    }


def annotate_joined_jobs(
    queryset: QuerySet[Job], recruiter: "RecruiterProfile | None"
) -> QuerySet[Job]:
    mine = Q(applications__recruiter=recruiter)
    held = JobAssignment.objects.filter(
        job=OuterRef("pk"), recruiter=recruiter, left_at__isnull=True
    )
    return (
        queryset.annotate(
            assigned=Exists(held),
            submitted_count=Count("applications", filter=mine, distinct=True),
            # Still in play: neither rejected nor hired.
            active_count=Count(
                "applications",
                filter=mine & ~Q(applications__stage__in=(Stage.REJECTED, Stage.ONBOARDED)),
                distinct=True,
            ),
            hired_count=Count(
                "applications", filter=mine & Q(applications__stage=Stage.ONBOARDED), distinct=True
            ),
            joined_at=Max(
                "assignments__joined_at",
                filter=Q(assignments__recruiter=recruiter, assignments__left_at__isnull=True),
            ),
            last_stage_change=Max("applications__stage_changed_at", filter=mine),
            # Both joins above fan the rows out, so count assignments by their own id.
            other_recruiters_count=Count(
                "assignments",
                filter=Q(assignments__left_at__isnull=True) & ~Q(assignments__recruiter=recruiter),
                distinct=True,
            ),
        )
        .annotate(last_activity_at=Coalesce("last_stage_change", "joined_at"))
        # Jobs they still hold first, then the removed ones they keep for their CVs.
        .order_by("-assigned", F("last_activity_at").desc(nulls_last=True), "-joined_at")
    )
