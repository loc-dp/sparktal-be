"""The marketplace a headhunter browses, joins and leaves jobs in."""

from typing import Any

from django.conf import settings
from django.db.models import QuerySet
from django.http import Http404
from django.shortcuts import get_object_or_404
from django_filters.rest_framework import DjangoFilterBackend
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.generics import ListAPIView, RetrieveAPIView
from rest_framework.permissions import BasePermission
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.jobs.access import jobs_joined_by, jobs_offered_to
from apps.jobs.api_common import _recruiter
from apps.jobs.distribution import join_marketplace_job, leave_job
from apps.jobs.marketplace import MarketplaceFilterSet, annotate_marketplace, marketplace_queryset
from apps.jobs.marketplace_serializers import (
    JoinResultSerializer,
    LeaveResultSerializer,
    MarketplaceJobListItemSerializer,
    MarketplaceJobSerializer,
)
from apps.jobs.models import Job
from apps.recruiters.access import IsApprovedRecruiter


class MarketplaceOn(BasePermission):
    """Every URL under `marketplace/` is a 404 unless `settings.MARKETPLACE_ENABLED`, for an
    anonymous caller too, so it runs before the login and recruiter checks."""

    def has_permission(self, request: Request, view: Any) -> bool:
        if not settings.MARKETPLACE_ENABLED:
            raise Http404
        return True


@extend_schema_view(get=extend_schema(operation_id="marketplace_jobs_list", tags=["marketplace"]))
class MarketplaceJobListView(ListAPIView[Job]):
    queryset = Job.objects.none()
    permission_classes = (MarketplaceOn, IsApprovedRecruiter)
    serializer_class = MarketplaceJobListItemSerializer
    filter_backends = (DjangoFilterBackend,)
    filterset_class = MarketplaceFilterSet

    def get_queryset(self) -> QuerySet[Job]:
        recruiter = _recruiter(self)
        return annotate_marketplace(marketplace_queryset(recruiter), recruiter)


@extend_schema_view(
    get=extend_schema(operation_id="marketplace_jobs_retrieve", tags=["marketplace"])
)
class MarketplaceJobDetailView(RetrieveAPIView[Job]):
    queryset = Job.objects.none()
    permission_classes = (MarketplaceOn, IsApprovedRecruiter)
    serializer_class = MarketplaceJobSerializer

    def get_queryset(self) -> QuerySet[Job]:
        # Also what they were assigned, which the list leaves out.
        recruiter = _recruiter(self)
        return annotate_marketplace(
            jobs_offered_to(recruiter).select_related("company", "office"), recruiter
        )


class MarketplaceActionView(APIView):
    permission_classes = (MarketplaceOn, IsApprovedRecruiter)


@extend_schema_view(
    post=extend_schema(
        operation_id="marketplace_jobs_join_create",
        tags=["marketplace"],
        request=None,
        responses=JoinResultSerializer,
    )
)
class MarketplaceJoinView(MarketplaceActionView):
    def post(self, request: Request, pk: str) -> Response:
        assignment, created = join_marketplace_job(pk, _recruiter(self))
        payload = {"assignment_id": assignment.pk, "joined": True}
        return Response(
            JoinResultSerializer(payload).data,
            status=status.HTTP_201_CREATED if created else status.HTTP_200_OK,
        )


@extend_schema_view(
    post=extend_schema(
        operation_id="marketplace_jobs_leave_create",
        tags=["marketplace"],
        request=None,
        responses=LeaveResultSerializer,
    )
)
class MarketplaceLeaveView(MarketplaceActionView):
    def post(self, request: Request, pk: str) -> Response:
        recruiter = _recruiter(self)
        # Any job they are on, closed or deleted too: they may always step off it.
        job = get_object_or_404(jobs_joined_by(recruiter), pk=pk)
        assignment = leave_job(job, recruiter)
        payload = {"assignment_id": assignment.pk, "joined": False, "left_at": assignment.left_at}
        return Response(LeaveResultSerializer(payload).data)
