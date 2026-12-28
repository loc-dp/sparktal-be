from collections.abc import Callable
from datetime import date
from functools import cached_property
from typing import Any

from django.db.models import Count, Max, OuterRef, Prefetch, Q, QuerySet, Subquery
from django.db.models.functions import Coalesce
from django.utils import timezone
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.exceptions import PermissionDenied
from rest_framework.filters import OrderingFilter
from rest_framework.generics import ListCreateAPIView, RetrieveAPIView, RetrieveUpdateDestroyAPIView
from rest_framework.permissions import AllowAny, BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.candidates.models import Stage
from apps.candidates.stages import waiting_new
from apps.core.views import ScopedObjectView
from apps.hiring.queues import (
    company_queue,
    job_stage_counts,
    jobs_needing_you,
    stage_notes,
    unanswered_questions,
)
from apps.jobs.access import NOT_YOURS, can_change_job, jobs_visible_to
from apps.jobs.api_common import _actor, _user
from apps.jobs.filters import JobFilterSet
from apps.jobs.lifecycle import (
    close_job,
    delete_job,
    post_job,
    reopen_job,
    submit_job,
    withdraw_job,
)
from apps.jobs.models import ChangeStatus, Job, JobAssignment, JobChangeRequest, JobStatus
from apps.jobs.proposals import is_admin
from apps.jobs.queries import annotate_guarantee, annotate_job_metrics
from apps.jobs.serializers import (
    JobCountsSerializer,
    JobListItemSerializer,
    JobOverviewSerializer,
    JobSerializer,
    PublicJobSerializer,
)
from apps.jobs.viewers import with_creator_membership_id


class CanAddJob(BasePermission):
    """Checked before validation so a recruiter gets 403, not a field error."""

    def has_permission(self, request: Request, view: APIView) -> bool:
        if request.method in ("GET", "HEAD", "OPTIONS"):
            return True
        return bool(request.user.has_perm("jobs.add_job"))


class StableOrderingFilter(OrderingFilter):
    """Ends every ordering on a unique key: rows tied on the requested keys (two jobs with the
    same attention) would otherwise come back in any order, and a page could repeat or skip a
    row. `current_stage` is exposed to the client but ranked in SQL."""

    TIE_BREAKERS = ("-created_at", "id")

    def get_ordering(self, request: Request, queryset: QuerySet[Any], view: APIView) -> list[str]:
        params = request.query_params.get(self.ordering_param, "")
        request_terms = [
            term.strip().replace("current_stage", "stage_rank") for term in params.split(",")
        ]
        valid = self.remove_invalid_fields(queryset, [t for t in request_terms if t], view, request)
        ordering = list(valid or self.get_default_ordering(view) or ())
        named = {term.lstrip("-") for term in ordering}
        return ordering + [term for term in self.TIE_BREAKERS if term.lstrip("-") not in named]


@extend_schema_view(
    get=extend_schema(operation_id="jobs_list", tags=["jobs"]),
    post=extend_schema(operation_id="jobs_create", tags=["jobs"]),
)
class JobListCreateView(ListCreateAPIView[Job]):
    permission_classes = (IsAuthenticated, CanAddJob)
    filter_backends = (DjangoFilterBackend, StableOrderingFilter)
    filterset_class = JobFilterSet
    ordering_fields = (
        "title",
        "created_at",
        "function",
        "stage_rank",
        "cv_count",
        "new_count",
        "days_open",
        "days_to_onboard",
        "attention",
    )
    ordering = ("-created_at",)

    def get_serializer_class(self) -> type[JobSerializer] | type[JobListItemSerializer]:
        return JobListItemSerializer if self.request.method == "GET" else JobSerializer

    def get_serializer_context(self) -> dict[str, Any]:
        context: dict[str, Any] = dict(super().get_serializer_context())
        if self.request.method == "GET":
            # One set per request, the same signal as the home page, so no row asks again.
            context["needing_you"] = jobs_needing_you(_actor(self), timezone.now())
            context["today"] = self.today
        return context

    @cached_property
    def today(self) -> date:
        """One reading of the local day per request, for the filter and the counts alike."""
        return timezone.localdate()

    def get_queryset(self) -> QuerySet[Job]:
        user = _user(self)
        pending = JobChangeRequest.objects.filter(job=OuterRef("pk"), status=ChangeStatus.PENDING)
        if not is_admin(user):
            pending = pending.filter(requested_by=user)
        counted = pending.order_by().values("job").annotate(total=Count("pk")).values("total")
        current = Prefetch(
            "assignments",
            queryset=JobAssignment.objects.filter(left_at__isnull=True)
            .select_related("recruiter")
            .order_by("recruiter__nickname", "pk"),
            to_attr="current_assignments",
        )
        metrics = annotate_job_metrics(
            jobs_visible_to(user)
            .select_related("company", "office")
            .prefetch_related("teams", current)
        )
        return annotate_guarantee(metrics, self.today).annotate(
            pending_changes=Coalesce(Subquery(counted), 0)
        )


@extend_schema_view(
    get=extend_schema(operation_id="jobs_retrieve", tags=["jobs"]),
    patch=extend_schema(operation_id="jobs_partial_update", tags=["jobs"]),
    delete=extend_schema(operation_id="jobs_destroy", tags=["jobs"]),
)
class JobDetailView(RetrieveUpdateDestroyAPIView[Job]):
    serializer_class = JobSerializer
    http_method_names = ("get", "patch", "delete", "head", "options")

    def get_queryset(self) -> QuerySet[Job]:
        jobs = jobs_visible_to(_user(self)).select_related("company", "office")
        working = (
            JobAssignment.objects.filter(job=OuterRef("pk"), left_at__isnull=True)
            .order_by()
            .values("job")
            .annotate(total=Count("pk"))
            .values("total")
        )
        return (
            with_creator_membership_id(jobs)
            .annotate(recruiter_count=Coalesce(Subquery(working), 0))
            .prefetch_related("teams")
        )

    def get_object(self) -> Job:
        job = super().get_object()
        if self.request.method == "PATCH" and not can_change_job(_user(self), job):
            raise PermissionDenied(NOT_YOURS)
        return job

    def perform_destroy(self, instance: Job) -> None:
        delete_job(instance, actor=_actor(self))


@extend_schema_view(get=extend_schema(operation_id="public_jobs_retrieve", tags=["public"]))
class PublicJobView(RetrieveAPIView[Job]):
    serializer_class = PublicJobSerializer
    permission_classes = (AllowAny,)
    authentication_classes = ()
    throttle_scope = "public_job"
    lookup_field = "share_token"

    def get_queryset(self) -> QuerySet[Job]:
        return Job.objects.filter(status=JobStatus.ACTIVE, deleted_at__isnull=True).select_related(
            "company", "office"
        )


@extend_schema_view(
    get=extend_schema(
        operation_id="jobs_counts_retrieve", tags=["jobs"], responses=JobCountsSerializer
    )
)
class JobCountsView(APIView):
    def get(self, request: Request) -> Response:
        rows = jobs_visible_to(_user(self)).values("status").annotate(total=Count("id"))
        counts = {str(status): 0 for status in JobStatus}
        for row in rows:
            counts[row["status"]] = row["total"]
        return Response(counts)


class JobActionView(ScopedObjectView[Job]):
    """Shared lookup: 404 when the user may not see this job."""

    def scope(self, user: User) -> QuerySet[Job]:
        return jobs_visible_to(user)


class JobTransitionView(JobActionView):
    """One lifecycle function, which checks the matching permission itself (403 if not)."""

    transition: Callable[..., Job]

    def post(self, request: Request, pk: str) -> Response:
        job = self.transition(self.scoped_object(), actor=_actor(self))
        return Response(JobSerializer(job, context={"request": request}).data)


def _transition_schema(operation_id: str) -> Any:
    return extend_schema_view(
        post=extend_schema(
            operation_id=operation_id, tags=["jobs"], request=None, responses=JobSerializer
        )
    )


@_transition_schema("jobs_submit_create")
class JobSubmitView(JobTransitionView):
    transition = staticmethod(submit_job)


@_transition_schema("jobs_withdraw_create")
class JobWithdrawView(JobTransitionView):
    transition = staticmethod(withdraw_job)


@_transition_schema("jobs_post_create")
class JobPostView(JobTransitionView):
    transition = staticmethod(post_job)


@_transition_schema("jobs_close_create")
class JobCloseView(JobTransitionView):
    transition = staticmethod(close_job)


@_transition_schema("jobs_reopen_create")
class JobReopenView(JobTransitionView):
    transition = staticmethod(reopen_job)


@extend_schema_view(
    get=extend_schema(
        operation_id="jobs_overview_retrieve", tags=["jobs"], responses=JobOverviewSerializer
    )
)
class JobOverviewView(JobActionView):
    def get(self, request: Request, pk: str) -> Response:
        job = self.scoped_object()
        user = _actor(self)
        applications = job.applications.select_related("candidate", "recruiter")

        counts = applications.aggregate(
            applicants=Count("id"),
            screen=Count("id", filter=Q(stage=Stage.SCREEN)),
            interviewing=Count("id", filter=Q(stage=Stage.INTERVIEW)),
            offer=Count("id", filter=Q(stage=Stage.OFFER)),
        )
        opened_at = job.published_at or job.created_at
        end = job.closed_at or timezone.now()
        today = timezone.localdate()

        payload: dict[str, object] = {
            "kpis": {
                "days_open": max((end - opened_at).days, 0),
                "applicants": counts["applicants"],
                "screen": counts["screen"],
                "interviewing": counts["interviewing"],
                "offer": counts["offer"],
            },
            "new_applicants": [
                {
                    "id": application.id,
                    "candidate_name": application.candidate.full_name,
                    "current_title": application.candidate.current_title,
                    "recruiter_nickname": application.recruiter.nickname,
                    "submitted_at": application.submitted_at,
                    "is_duplicate": application.is_duplicate,
                }
                for application in applications.filter(waiting_new()).order_by("-submitted_at")[:5]
            ],
            "rejection_log": [
                {
                    "id": application.id,
                    "candidate_name": application.candidate.full_name,
                    "reason": application.rejected_reason,
                    "reason_code": application.rejected_reason_code,
                    "rejected_at": application.stage_changed_at,
                }
                for application in applications.filter(stage=Stage.REJECTED).order_by(
                    "-stage_changed_at"
                )[:20]
            ],
            "recruiters": _recruiter_lanes(job),
            "note_for_recruiters": job.note_for_recruiters,
            # The queue's rule (live jobs only), so the overview agrees with the list and home.
            "unanswered_questions": unanswered_questions(Job.objects.filter(pk=job.pk)).count(),
            "stage_counts": job_stage_counts([job.pk])[job.pk],
            "stage_notes": stage_notes(Job.objects.filter(pk=job.pk), today),
            "needs_you": company_queue(user, today, job),
        }
        return Response(JobOverviewSerializer(payload).data)


def _recruiter_lanes(job: Job) -> list[dict[str, object]]:
    """Each headhunter with a CV on the job: how many, the latest, and where they stand."""
    per_stage = {stage: Count("id", filter=Q(stage=stage)) for stage in Stage.values}
    rows = (
        job.applications.values("recruiter__id", "recruiter__nickname")
        .annotate(total=Count("id"), latest=Max("submitted_at"), **per_stage)
        .order_by("-total", "recruiter__nickname")
    )
    return [
        {
            "id": row["recruiter__id"],
            "nickname": row["recruiter__nickname"],
            "cv_count": row["total"],
            "last_submitted_at": row["latest"],
            "stage_counts": {stage: dict(row)[stage] for stage in Stage.values},
        }
        for row in rows
    ]
