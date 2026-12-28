"""What waits on the company: review deck, home queue, approvals, job pipeline."""

from typing import Any

from django.db.models import QuerySet
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.companies.access import NO_COMPANY, membership_of
from apps.core.query import uuid_param
from apps.core.views import ScopedObjectView
from apps.hiring.api import acting_user
from apps.hiring.pipeline import pipeline_payload
from apps.hiring.queues import company_queue, review_count, review_queue, waiting_approvals
from apps.hiring.serializers import (
    CompanyQueueSerializer,
    PipelineSerializer,
    ReviewCountSerializer,
    ReviewItemSerializer,
    WaitingApprovalSerializer,
)
from apps.jobs.access import jobs_visible_to
from apps.jobs.models import Job


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="approval_requests_waiting_list",
        responses=WaitingApprovalSerializer(many=True),
    )
)
class WaitingApprovalsView(APIView):
    """Requests waiting for the caller's decision, oldest first (the Home box)."""

    def get(self, request: Request) -> Response:
        user = acting_user(request)
        waiting = waiting_approvals(user).select_related(
            "application__job", "application__candidate", "requested_by"
        )
        return Response(WaitingApprovalSerializer(waiting, many=True).data)


def company_member(request: Request) -> User:
    user = acting_user(request)
    if membership_of(user) is None:
        raise NotFound(NO_COMPANY)
    return user


REVIEW_ORDERINGS = {"submitted_at": "oldest", "-submitted_at": "newest"}


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_review_queue_list",
        parameters=[
            OpenApiParameter("job", OpenApiTypes.UUID),
            OpenApiParameter(
                "ordering", OpenApiTypes.STR, enum=list(REVIEW_ORDERINGS), default="submitted_at"
            ),
        ],
        responses=ReviewItemSerializer(many=True),
    )
)
class ReviewQueueView(APIView):
    """Every new CV on the jobs the caller sees, as one deck: not paginated, at most 200."""

    def get(self, request: Request) -> Response:
        user = company_member(request)
        params = request.query_params
        ordering = params.get("ordering", "submitted_at")
        if ordering not in REVIEW_ORDERINGS:
            raise ValidationError(
                {"ordering": [f"Unknown ordering '{ordering}'."]}, code="invalid_request"
            )
        job = None
        if job_id := uuid_param(params, "job"):
            job = get_object_or_404(jobs_visible_to(user), pk=job_id)
        items = review_queue(user, job, REVIEW_ORDERINGS[ordering])
        return Response(ReviewItemSerializer(items, many=True).data)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_review_queue_count_retrieve",
        responses=ReviewCountSerializer,
    )
)
class ReviewQueueCountView(APIView):
    def get(self, request: Request) -> Response:
        return Response({"count": review_count(company_member(request))})


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="company_queue_retrieve",
        responses=CompanyQueueSerializer,
    )
)
class CompanyQueueView(APIView):
    """What waits on the caller: new CVs, interviews to book, offers, questions, approvals."""

    def get(self, request: Request) -> Response:
        user = company_member(request)
        rows = company_queue(user, timezone.localdate())
        return Response(CompanyQueueSerializer({"rows": rows}).data)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"], operation_id="jobs_pipeline_retrieve", responses=PipelineSerializer
    )
)
class JobPipelineView(ScopedObjectView[Job]):
    """All of a job's applications at once, not paginated: at most 1000, newest first."""

    def scope(self, user: User) -> QuerySet[Job]:
        return jobs_visible_to(user)

    def get(self, request: Request, pk: Any) -> Response:
        job = self.scoped_object()
        return Response(PipelineSerializer(pipeline_payload(acting_user(request), job)).data)
