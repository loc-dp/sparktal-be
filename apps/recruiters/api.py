from django.contrib.auth import login
from django.db.models import Count, Exists, OuterRef, Q, QuerySet
from django.http import Http404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, status
from rest_framework.generics import ListAPIView, RetrieveAPIView, RetrieveUpdateAPIView
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import ScopedRateThrottle
from rest_framework.views import APIView

from apps.candidates.models import Application, Stage
from apps.companies.models import Company
from apps.jobs.access import jobs_joined_by, jobs_open_to, live_jobs
from apps.jobs.marketplace import annotate_joined_jobs
from apps.jobs.models import Job, JobStatus
from apps.recruiters.access import IsApprovedRecruiter, approved_recruiter, recruiter_profile_of
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.serializers import (
    NicknameCheckSerializer,
    RecruiterCompanySerializer,
    RecruiterJobCountsSerializer,
    RecruiterJobDetailSerializer,
    RecruiterJobSerializer,
    RecruiterOverviewSerializer,
    RecruiterProfileSerializer,
    SignupResultSerializer,
    SignupSerializer,
    clean_nickname,
    nickname_is_free,
)

LOGIN_BACKEND = "allauth.account.auth_backends.AuthenticationBackend"


@extend_schema_view(
    post=extend_schema(
        tags=["recruiters"],
        operation_id="recruiters_signup_create",
        request=SignupSerializer,
        responses={201: SignupResultSerializer},
    )
)
class SignupView(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "signup"

    def post(self, request: Request) -> Response:
        serializer = SignupSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        profile = serializer.save()
        login(request._request, profile.user, backend=LOGIN_BACKEND)
        return Response(
            {"id": profile.pk, "nickname": profile.nickname, "status": profile.status},
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    get=extend_schema(
        tags=["recruiters"],
        operation_id="recruiters_nickname_check_retrieve",
        parameters=[OpenApiParameter("nickname", OpenApiTypes.STR, required=True)],
        responses=NicknameCheckSerializer,
    )
)
class NicknameCheckView(APIView):
    permission_classes = (AllowAny,)
    throttle_classes = (ScopedRateThrottle,)
    throttle_scope = "nickname"

    def get(self, request: Request) -> Response:
        try:
            candidate = clean_nickname(request.query_params.get("nickname", ""))
        except serializers.ValidationError:
            return Response({"available": False})
        return Response({"available": nickname_is_free(candidate)})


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
                raise serializers.ValidationError({"state": ["Pick open or closed."]})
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
