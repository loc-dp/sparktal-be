"""Candidate detail: one application as the company sees it, and the commands on it."""

from typing import Any, cast

from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.core.errors import with_params
from apps.hiring.access import DETAIL_HINTS, company_application_or_404, teammates_who_can_view
from apps.hiring.actions import revert_action
from apps.hiring.duplicates import request_duplicate_review
from apps.hiring.errors import conflicts_as_409
from apps.hiring.models import ApprovalRequest, StageAction
from apps.hiring.placements import PlacementConflict
from apps.hiring.serializers import (
    ONLY_APPROVER,
    PICK_A_TEAMMATE,
    ApplicationDetailSerializer,
    ApprovalCreateSerializer,
    ApprovalDecisionSerializer,
    ArchiveSerializer,
    HireSerializer,
    InterviewCreateSerializer,
    OfferSerializer,
    RevertSerializer,
    TeammateSerializer,
)
from apps.hiring.workflow import (
    archive,
    decide_approval,
    make_offer,
    mark_hired,
    move_forward,
    request_approval,
    schedule_interview,
)
from apps.jobs.access import can_view_job


def acting_user(request: Request) -> User:
    return cast(User, request.user)


def detail_response(
    request: Request,
    application: Application,
    *,
    code: int = status.HTTP_200_OK,
    action: StageAction | None = None,
) -> Response:
    """The fresh detail; `action` is the command it answers, whose id the undo toast needs."""
    fresh = (
        Application.objects.select_related(*DETAIL_HINTS, "placement")
        .prefetch_related("interviews")
        .get(pk=application.pk)
    )
    action_id = action.pk if action is not None and action.revertible else None
    context = {"request": request, "action_id": action_id}
    return Response(ApplicationDetailSerializer(fresh, context=context).data, status=code)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"], operation_id="applications_retrieve", responses=ApplicationDetailSerializer
    )
)
class ApplicationDetailView(APIView):
    def get(self, request: Request, pk: Any) -> Response:
        return detail_response(request, company_application_or_404(acting_user(request), pk))


class StageCommandView(APIView):
    """POST runs one stage command and answers with the fresh detail, plus the `action_id`
    to undo it with when the command can be undone."""

    def run(self, request: Request, application: Application) -> StageAction | None:
        raise NotImplementedError

    def post(self, request: Request, pk: Any) -> Response:
        application = company_application_or_404(acting_user(request), pk)
        with conflicts_as_409():
            action = self.run(request, application)
        return detail_response(request, application, action=action)


def command_schema(operation_id: str, body: Any = None) -> Any:
    return extend_schema_view(
        post=extend_schema(
            tags=["hiring"],
            operation_id=operation_id,
            request=body,
            responses=ApplicationDetailSerializer,
        )
    )


@command_schema("applications_move_forward_create")
class MoveForwardView(StageCommandView):
    def run(self, request: Request, application: Application) -> StageAction:
        return move_forward(application, acting_user(request))


@command_schema("applications_offer_create", OfferSerializer)
class OfferView(StageCommandView):
    def run(self, request: Request, application: Application) -> StageAction:
        payload = OfferSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return make_offer(
            application, payload.validated_data.get("expires_on"), acting_user(request)
        )


@command_schema("applications_hire_create", HireSerializer)
class HireView(StageCommandView):
    def run(self, request: Request, application: Application) -> StageAction:
        payload = HireSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        try:
            return mark_hired(
                application, payload.validated_data["start_date"], acting_user(request)
            )
        except PlacementConflict as error:
            raise ValidationError({"start_date": [str(error)]}) from error


@command_schema("applications_archive_create", ArchiveSerializer)
class ArchiveView(StageCommandView):
    def run(self, request: Request, application: Application) -> StageAction:
        payload = ArchiveSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        return archive(
            application,
            payload.validated_data["reason_code"],
            payload.validated_data["reason"],
            acting_user(request),
        )


@command_schema("applications_duplicate_review_create")
class DuplicateReviewView(StageCommandView):
    """Ask Sparktal to look at a duplicate again; it leaves the review queue."""

    def run(self, request: Request, application: Application) -> None:
        request_duplicate_review(application, acting_user(request))
        return None


@command_schema("applications_revert_create", RevertSerializer)
class RevertView(StageCommandView):
    """Undo the caller's own newest stage command, within 10 minutes."""

    def run(self, request: Request, application: Application) -> None:
        payload = RevertSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        action_id = payload.validated_data["action_id"]
        # 404, like the application itself, for an id that is not one of this application's.
        if not StageAction.objects.filter(pk=action_id, application=application).exists():
            raise NotFound
        revert_action(action_id, acting_user(request))
        return None


@extend_schema_view(
    post=extend_schema(
        tags=["hiring"],
        operation_id="applications_interviews_create",
        request=InterviewCreateSerializer,
        responses={201: ApplicationDetailSerializer},
    )
)
class InterviewCreateView(APIView):
    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        application = company_application_or_404(user, pk)
        payload = InterviewCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        with conflicts_as_409():
            schedule_interview(application, created_by=user, **payload.validated_data)
        return detail_response(request, application, code=status.HTTP_201_CREATED)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_approvers_list",
        responses=TeammateSerializer(many=True),
    )
)
class ApproversView(APIView):
    def get(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        application = company_application_or_404(user, pk)
        teammates = teammates_who_can_view(application, excluding=user)
        return Response(TeammateSerializer(teammates, many=True).data)


@extend_schema_view(
    post=extend_schema(
        tags=["hiring"],
        operation_id="applications_approval_requests_create",
        request=ApprovalCreateSerializer,
        responses={201: ApplicationDetailSerializer},
    )
)
class ApprovalRequestCreateView(APIView):
    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        application = company_application_or_404(user, pk)
        payload = ApprovalCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        wanted = payload.validated_data["approver_id"]
        approver = next(
            (
                member
                for member in teammates_who_can_view(application, excluding=user)
                if member.pk == wanted
            ),
            None,
        )
        if approver is None:
            raise ValidationError({"approver_id": [PICK_A_TEAMMATE]})
        with conflicts_as_409():
            request_approval(
                application,
                requested_by=user,
                approver=approver,
                note=payload.validated_data["note"],
            )
        return detail_response(request, application, code=status.HTTP_201_CREATED)


@extend_schema_view(
    post=extend_schema(
        tags=["hiring"],
        operation_id="approval_requests_decision_create",
        request=ApprovalDecisionSerializer,
        responses=ApplicationDetailSerializer,
    )
)
class ApprovalDecisionView(APIView):
    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        approval = get_object_or_404(
            ApprovalRequest.objects.select_related("application__job", "approver"), pk=pk
        )
        if not can_view_job(user, approval.application.job):
            raise Http404
        if approval.approver_id != user.pk:
            name = approval.approver.full_name
            raise PermissionDenied(
                ONLY_APPROVER.format(name=name), code=with_params("only_approver", name=name)
            )
        payload = ApprovalDecisionSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        with conflicts_as_409():
            decide_approval(
                approval,
                approve=payload.validated_data["approve"],
                note=payload.validated_data["note"],
            )
        return detail_response(request, approval.application)
