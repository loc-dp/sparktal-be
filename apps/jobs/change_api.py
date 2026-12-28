"""Proposals to change a job: asking, listing and deciding."""

from django.db.models import QuerySet
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import ParseError, PermissionDenied
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response

from apps.accounts.models import User
from apps.core.errors import coded
from apps.core.views import ScopedObjectView
from apps.jobs.access import jobs_visible_to
from apps.jobs.api_common import _actor, _user
from apps.jobs.change_serializers import (
    ChangeRequestCreateSerializer,
    ChangeRequestDecisionSerializer,
    ChangeRequestSerializer,
)
from apps.jobs.models import ChangeStatus, JobChangeRequest
from apps.jobs.proposals import (
    approve_change,
    change_requests_visible_to,
    is_admin,
    propose_change,
    reject_change,
    withdraw_change,
)

ADMIN_ONLY_PROPOSALS = coded("Only a company admin can see every proposal.", "admin_only_proposals")


@extend_schema_view(
    get=extend_schema(
        operation_id="jobs_change_requests_list",
        tags=["jobs"],
        responses=ChangeRequestSerializer,
        parameters=[
            OpenApiParameter(
                "status",
                str,
                enum=["pending", "approved", "rejected", "withdrawn", "all"],
                description="Which proposals to list. Defaults to pending.",
            )
        ],
    ),
    post=extend_schema(
        operation_id="jobs_change_requests_create",
        tags=["jobs"],
        description="Propose an edit, close, reopen or delete of the job to the company admins.",
        request=ChangeRequestCreateSerializer,
        responses={201: ChangeRequestSerializer},
    ),
)
class JobChangeRequestListCreateView(ListAPIView[JobChangeRequest]):
    """Proposals on one job that the viewer may see (admins all, a requester their own).

    Pending by default; ``?status=`` picks another state or ``all``.
    """

    serializer_class = ChangeRequestSerializer
    queryset = JobChangeRequest.objects.none()

    def get_queryset(self) -> QuerySet[JobChangeRequest]:
        job = get_object_or_404(jobs_visible_to(_user(self)), pk=self.kwargs["pk"])
        wanted = self.request.query_params.get("status", ChangeStatus.PENDING.value)
        if wanted != "all" and wanted not in ChangeStatus.values:
            raise ParseError("Unknown status.", code="invalid_request")
        queryset = change_requests_visible_to(_user(self)).filter(job=job)
        if wanted != "all":
            queryset = queryset.filter(status=wanted)
        return queryset.select_related("job", "requested_by", "reviewed_by").order_by("-created_at")

    def post(self, request: Request, pk: str) -> Response:
        job = get_object_or_404(jobs_visible_to(_user(self)), pk=pk)
        form = ChangeRequestCreateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        change = propose_change(
            job,
            actor=_actor(self),
            kind=form.validated_data["kind"],
            changes=form.validated_data.get("changes"),
        )
        return Response(ChangeRequestSerializer(change).data, status=status.HTTP_201_CREATED)


@extend_schema_view(
    get=extend_schema(
        operation_id="company_change_requests_list",
        tags=["jobs"],
        responses=ChangeRequestSerializer,
    )
)
class CompanyChangeRequestListView(ListAPIView[JobChangeRequest]):
    """Every pending proposal in the company: the admin's inbox."""

    serializer_class = ChangeRequestSerializer
    queryset = JobChangeRequest.objects.none()

    def get_queryset(self) -> QuerySet[JobChangeRequest]:
        if not is_admin(_user(self)):
            raise PermissionDenied(ADMIN_ONLY_PROPOSALS)
        return (
            change_requests_visible_to(_user(self))
            .filter(status=ChangeStatus.PENDING)
            .select_related("job", "requested_by", "reviewed_by")
        )


class ChangeRequestActionView(ScopedObjectView[JobChangeRequest]):
    """404 unless the viewer may see the request; the decision functions check the rest."""

    def scope(self, user: User) -> QuerySet[JobChangeRequest]:
        return change_requests_visible_to(user)

    def respond(self, change: JobChangeRequest) -> Response:
        change = JobChangeRequest.objects.select_related("job", "requested_by", "reviewed_by").get(
            pk=change.pk
        )
        return Response(ChangeRequestSerializer(change).data)


@extend_schema_view(
    post=extend_schema(
        operation_id="change_requests_approve_create",
        tags=["jobs"],
        request=None,
        responses=ChangeRequestSerializer,
    )
)
class ChangeRequestApproveView(ChangeRequestActionView):
    def post(self, request: Request, pk: str) -> Response:
        change = self.scoped_object()
        approve_change(change, actor=_actor(self))
        return self.respond(change)


@extend_schema_view(
    post=extend_schema(
        operation_id="change_requests_reject_create",
        tags=["jobs"],
        request=ChangeRequestDecisionSerializer,
        responses=ChangeRequestSerializer,
    )
)
class ChangeRequestRejectView(ChangeRequestActionView):
    def post(self, request: Request, pk: str) -> Response:
        change = self.scoped_object()
        form = ChangeRequestDecisionSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        reject_change(change, actor=_actor(self), note=form.validated_data["note"])
        return self.respond(change)


@extend_schema_view(
    post=extend_schema(
        operation_id="change_requests_withdraw_create",
        tags=["jobs"],
        request=None,
        responses=ChangeRequestSerializer,
    )
)
class ChangeRequestWithdrawView(ChangeRequestActionView):
    def post(self, request: Request, pk: str) -> Response:
        change = self.scoped_object()
        withdraw_change(change, actor=_actor(self))
        return self.respond(change)
