"""Hires and what follows them: the company's list, and the recruiter's earnings."""

from typing import Any

from django.db.models import QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework.exceptions import NotFound
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.companies.access import NO_COMPANY, membership_of
from apps.core.pagination import DefaultPagination
from apps.core.query import choice_param, uuid_param
from apps.hiring.api import acting_user
from apps.hiring.errors import conflicts_as_409
from apps.hiring.models import Placement
from apps.hiring.placements import (
    ENDED,
    PayoutStatus,
    PlacementStatus,
    change_start_date,
    filter_by_status,
    placement_state,
    report_outcome,
)
from apps.hiring.serializers import (
    CompanyPlacementSerializer,
    PlacementReportSerializer,
    PlacementStartDateSerializer,
    RecruiterPlacementListSerializer,
)
from apps.jobs.access import can_view_job, jobs_visible_to
from apps.recruiters.access import IsApprovedRecruiter, approved_recruiter

PLACEMENT_RELATED = (
    "application__candidate",
    "application__job__company",
    "application__recruiter",
)


def placement_or_404(user: User, pk: Any) -> Placement:
    """404, not 403, so nobody can probe placements outside the jobs they see."""
    placement = get_object_or_404(Placement.objects.select_related(*PLACEMENT_RELATED), pk=pk)
    if not can_view_job(user, placement.application.job):
        raise Http404
    return placement


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="company_placements_list",
        parameters=[
            OpenApiParameter(
                "status",
                OpenApiTypes.STR,
                enum=[*PlacementStatus.values, ENDED],
                description="`ended` is a no-show or a leave.",
            ),
            OpenApiParameter("job", OpenApiTypes.UUID),
        ],
    )
)
class CompanyPlacementListView(ListAPIView[Placement]):
    """Everyone the company hired on the jobs the member sees, newest start date first."""

    serializer_class = CompanyPlacementSerializer
    pagination_class = DefaultPagination

    def get_queryset(self) -> QuerySet[Placement]:
        user = acting_user(self.request)
        if membership_of(user) is None:
            raise NotFound(NO_COMPANY)
        placements = Placement.objects.filter(
            application__job__in=jobs_visible_to(user)
        ).select_related(*PLACEMENT_RELATED)
        params = self.request.query_params
        if wanted := choice_param(params, "status", [*PlacementStatus.values, ENDED]):
            placements = filter_by_status(placements, wanted, timezone.localdate())
        if job_id := uuid_param(params, "job"):
            placements = placements.filter(application__job_id=job_id)
        return placements.order_by("-start_date", "-id")


@extend_schema_view(
    patch=extend_schema(
        tags=["hiring"],
        operation_id="placements_partial_update",
        request=PlacementStartDateSerializer,
        responses=CompanyPlacementSerializer,
    )
)
class PlacementDetailView(APIView):
    def patch(self, request: Request, pk: Any) -> Response:
        placement = placement_or_404(acting_user(request), pk)
        payload = PlacementStartDateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        with conflicts_as_409():
            changed = change_start_date(
                placement, payload.validated_data["start_date"], timezone.localdate()
            )
        return placement_response(request, changed)


@extend_schema_view(
    post=extend_schema(
        tags=["hiring"],
        operation_id="placements_report_create",
        request=PlacementReportSerializer,
        responses=CompanyPlacementSerializer,
    )
)
class PlacementReportView(APIView):
    """The candidate never came, or left during the guarantee."""

    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        placement = placement_or_404(user, pk)
        payload = PlacementReportSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        with conflicts_as_409():
            reported = report_outcome(
                placement,
                user,
                payload.validated_data["outcome"],
                payload.validated_data["ended_on"],
                payload.validated_data["note"],
                timezone.localdate(),
                payload.validated_data.get("leave_reason", ""),
            )
        return placement_response(request, reported)


def placement_response(request: Request, placement: Placement) -> Response:
    fresh = Placement.objects.select_related(*PLACEMENT_RELATED).get(pk=placement.pk)
    return Response(CompanyPlacementSerializer(fresh, context={"request": request}).data)


@extend_schema_view(
    get=extend_schema(
        tags=["recruiters"],
        operation_id="recruiters_me_placements_list",
        responses=RecruiterPlacementListSerializer,
    )
)
class RecruiterPlacementListView(APIView):
    """The recruiter's hires with what they earn, and the totals for the Earnings header."""

    permission_classes = (IsApprovedRecruiter,)

    def get(self, request: Request) -> Response:
        profile = approved_recruiter(request.user)
        assert profile is not None, "IsApprovedRecruiter must run before this view"
        placements = list(
            Placement.objects.filter(application__recruiter=profile)
            .select_related(*PLACEMENT_RELATED)
            .order_by("-start_date", "-id")
        )
        today = timezone.localdate()
        states = [placement_state(placement, today) for placement in placements]
        summary = {
            "paid_total": sum(int(p.paid_amount) for p in placements if p.paid_amount is not None),
            "due_count": sum(state.payout_status == PayoutStatus.DUE for state in states),
            "in_guarantee_count": sum(
                state.status == PlacementStatus.IN_GUARANTEE for state in states
            ),
            "starting_count": sum(state.status == PlacementStatus.STARTING for state in states),
        }
        body = RecruiterPlacementListSerializer(
            {"summary": summary, "results": placements},
            context={"request": request, "today": today},
        )
        return Response(body.data)
