from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.http import Http404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers
from rest_framework.exceptions import PermissionDenied
from rest_framework.generics import ListAPIView, RetrieveAPIView, RetrieveUpdateAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.candidates.models import Application, Stage
from apps.companies.models import Company
from apps.core.errors import coded
from apps.jobs.access import jobs_joined_by, jobs_open_to, live_jobs
from apps.jobs.bounty import commission_estimate
from apps.jobs.marketplace import annotate_joined_jobs
from apps.jobs.models import Job, JobStatus
from apps.recruiters.access import IsApprovedRecruiter, approved_recruiter, recruiter_profile_of
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.serializers import (
    RecruiterCompanySerializer,
    RecruiterJobCountsSerializer,
    RecruiterJobDetailSerializer,
    RecruiterJobSerializer,
    RecruiterOverviewSerializer,
    RecruiterProfileSerializer,
    RecruiterVaultSerializer,
)

PROFILE_REJECTED = coded("Rejected recruiter profiles cannot be edited.", "profile_rejected")


@extend_schema_view(
    get=extend_schema(
        tags=["recruiters"],
        operation_id="recruiters_me_retrieve",
        responses=RecruiterProfileSerializer,
    ),
    patch=extend_schema(
        tags=["recruiters"],
        operation_id="recruiters_me_partial_update",
        request=RecruiterProfileSerializer,
        responses=RecruiterProfileSerializer,
    ),
)
class RecruiterMeView(RetrieveUpdateAPIView[RecruiterProfile]):
    serializer_class = RecruiterProfileSerializer
    http_method_names = ("get", "patch", "head", "options")

    def get_object(self) -> RecruiterProfile:
        profile = recruiter_profile_of(self.request.user)
        if profile is None:
            raise Http404
        if self.request.method == "PATCH" and profile.status == RecruiterStatus.REJECTED:
            raise PermissionDenied(PROFILE_REJECTED)
        return profile


def _recruiter(view: APIView) -> RecruiterProfile:
    profile = approved_recruiter(view.request.user)
    assert profile is not None, "IsApprovedRecruiter must run before this view"
    return profile


# What the "closed" tab holds: a closed job, or one the company has deleted.
CLOSED_JOBS = Q(status=JobStatus.CLOSED) | Q(deleted_at__isnull=False)
JOB_STATES = ("open", "closed")


@extend_schema_view(
    get=extend_schema(
        operation_id="recruiters_jobs_list",
        tags=["recruiters"],
        parameters=[
            OpenApiParameter(
                "state",
                OpenApiTypes.STR,
                enum=list(JOB_STATES),
                description="Only open jobs, or only closed and removed ones; all when absent.",
            )
        ],
    )
)
class RecruiterJobsListView(ListAPIView[Job]):
    queryset = Job.objects.none()
    permission_classes = (IsApprovedRecruiter,)
    serializer_class = RecruiterJobSerializer

    def get_queryset(self) -> QuerySet[Job]:
        recruiter = _recruiter(self)
        jobs = jobs_open_to(recruiter)
        state = self.request.query_params.get("state")
        if state is not None:
            if state not in JOB_STATES:
                raise serializers.ValidationError(
                    {"state": ["Pick open or closed."]}, code="invalid_request"
                )
            jobs = jobs.filter(CLOSED_JOBS) if state == "closed" else jobs.exclude(CLOSED_JOBS)
        return annotate_joined_jobs(jobs.select_related("company", "office"), recruiter)


@extend_schema_view(
    get=extend_schema(
        operation_id="recruiters_jobs_counts_retrieve",
        tags=["recruiters"],
        responses=RecruiterJobCountsSerializer,
    )
)
class RecruiterJobCountsView(APIView):
    """How many jobs sit in each tab of My jobs."""

    permission_classes = (IsApprovedRecruiter,)

    def get(self, request: Request) -> Response:
        counts = jobs_open_to(_recruiter(self)).aggregate(
            open=Count("pk", filter=~CLOSED_JOBS), closed=Count("pk", filter=CLOSED_JOBS)
        )
        return Response(RecruiterJobCountsSerializer(counts).data)


@extend_schema_view(get=extend_schema(operation_id="recruiters_jobs_retrieve", tags=["recruiters"]))
class RecruiterJobDetailView(RetrieveAPIView[Job]):
    """A job the headhunter holds or has a CV on, closed or removed too; any other is 404."""

    queryset = Job.objects.none()
    permission_classes = (IsApprovedRecruiter,)
    serializer_class = RecruiterJobDetailSerializer

    def get_queryset(self) -> QuerySet[Job]:
        recruiter = _recruiter(self)
        return annotate_joined_jobs(
            jobs_open_to(recruiter).select_related("company", "office"), recruiter
        )


@extend_schema_view(
    get=extend_schema(operation_id="recruiters_companies_retrieve", tags=["recruiters"])
)
class RecruiterCompanyView(RetrieveAPIView[Company]):
    """A company with a job the headhunter may open; any other, or an unknown id, is 404."""

    queryset = Company.objects.none()
    permission_classes = (IsApprovedRecruiter,)
    serializer_class = RecruiterCompanySerializer

    def get_queryset(self) -> QuerySet[Company]:
        openable = jobs_open_to(_recruiter(self)).filter(company_id=OuterRef("pk"))
        return Company.objects.filter(Exists(openable)).prefetch_related("offices")


SCREENED_STAGES = (Stage.SCREEN, Stage.INTERVIEW, Stage.OFFER, Stage.ONBOARDED)
WAITING_LIMIT = 4


@extend_schema_view(
    get=extend_schema(
        operation_id="recruiters_overview_retrieve",
        tags=["recruiters"],
        responses=RecruiterOverviewSerializer,
    )
)
class RecruiterOverviewView(APIView):
    permission_classes = (IsApprovedRecruiter,)

    def get(self, request: Request) -> Response:
        recruiter = _recruiter(self)
        joined = list(
            annotate_joined_jobs(
                jobs_joined_by(recruiter).select_related("company", "office"), recruiter
            )
        )
        # A CV can only go to a live job (`can_submit_to_job`), so a closed, deleted or bounty-less
        # one is not waiting for one. It still counts as a current job, and stays in the vault.
        live_ids = set(
            live_jobs().filter(pk__in=[job.pk for job in joined]).values_list("pk", flat=True)
        )
        waiting = [
            job
            for job in joined
            if job.pk in live_ids and job.submitted_count == 0  # type: ignore[attr-defined]
        ]
        counts = Application.objects.filter(recruiter=recruiter).aggregate(
            cv_sent=Count("id"),
            cv_screened=Count("id", filter=Q(stage__in=SCREENED_STAGES)),
            cv_in_interviews=Count("id", filter=Q(stage=Stage.INTERVIEW)),
            offer=Count("id", filter=Q(stage=Stage.OFFER)),
        )
        payload = {
            **counts,
            "current_jobs": len(joined),
            "jobs_waiting_for_cv": len(waiting),
            # The jobs themselves: `WaitingJobSerializer` picks what a headhunter may read.
            "waiting_jobs": waiting[:WAITING_LIMIT],
        }
        return Response(RecruiterOverviewSerializer(payload).data)


# The stages the vault shows apart, and every stage it adds money up for.
VAULT_PIPELINE = (Stage.SCREEN, Stage.INTERVIEW, Stage.OFFER)
VAULT_STAGES = (*VAULT_PIPELINE, Stage.ONBOARDED)


@extend_schema_view(
    get=extend_schema(
        operation_id="recruiters_vault_retrieve",
        tags=["recruiters"],
        responses=RecruiterVaultSerializer,
    )
)
class RecruiterVaultView(APIView):
    """What the caller's CVs could earn, over every one of them: a CV is worth its job's
    commission estimate, or 0 without one, whether or not the job is still open. Onboarded is
    kept apart from the pipeline; no other stage counts."""

    permission_classes = (IsApprovedRecruiter,)

    def get(self, request: Request) -> Response:
        groups = list(
            Application.objects.filter(recruiter=_recruiter(self), stage__in=VAULT_STAGES)
            .values_list("job_id", "stage")
            .annotate(total=Count("pk"))
            .order_by()
        )
        # Only what `commission_estimate` reads: a job row holds the whole posting.
        jobs = Job.objects.only(
            "bounty_type", "bounty_pct", "bounty_amount", "salary_min", "salary_max"
        ).in_bulk({job_id for job_id, _, _ in groups})
        by_stage: dict[str, int] = dict.fromkeys(VAULT_PIPELINE, 0)
        cvs: dict[str, int] = dict.fromkeys(VAULT_PIPELINE, 0)
        onboarded = 0
        for job_id, stage, count in groups:
            money = int(commission_estimate(jobs[job_id]) or 0) * count
            if stage == Stage.ONBOARDED:
                onboarded += money
            else:
                by_stage[stage] += money
                cvs[stage] += count
        payload = {
            "by_stage": by_stage,
            "cvs": cvs,
            "pipeline": sum(by_stage.values()),
            "onboarded": onboarded,
        }
        return Response(RecruiterVaultSerializer(payload).data)
