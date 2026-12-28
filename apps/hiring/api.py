"""Candidate detail: one application as the company sees it.

A few endpoints also serve the recruiter who submitted the candidate.
"""

import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any, cast

from django.core.cache import cache
from django.db.models import QuerySet
from django.http import Http404
from django.http.response import HttpResponseBase
from django.shortcuts import get_object_or_404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import (
    APIException,
    NotFound,
    PermissionDenied,
    ValidationError,
)
from rest_framework.generics import ListAPIView
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.chat.api import MESSAGE_PAGE_PARAMETERS, message_page
from apps.chat.mentions import resolve_mentions
from apps.chat.serializers import DiscussionPageSerializer, MessageSerializer
from apps.chat.signals import ensure_candidate_channel
from apps.companies.access import NO_COMPANY, membership_of
from apps.core.documents import extract_text
from apps.core.errors import with_params
from apps.core.http import file_response
from apps.core.pagination import DefaultPagination
from apps.core.throttling import WriteScopedThrottleMixin
from apps.hiring.access import (
    DETAIL_HINTS,
    company_application_or_404,
    shared_application_or_404,
    teammates_who_can_view,
)
from apps.hiring.actions import revert_action
from apps.hiring.cv import CvKind, cv_kind
from apps.hiring.discussion import post_message
from apps.hiring.duplicates import duplicate_owner, request_duplicate_review, visible_first_jobs
from apps.hiring.models import (
    ApprovalRequest,
    CandidateNote,
    Feedback,
    Interview,
    Placement,
    StageAction,
)
from apps.hiring.placements import (
    ENDED,
    PayoutStatus,
    PlacementConflict,
    PlacementStatus,
    change_start_date,
    filter_by_status,
    placement_state,
    report_outcome,
)
from apps.hiring.queues import company_queue, review_count, review_queue, waiting_approvals
from apps.hiring.serializers import (
    NOT_YOUR_NOTE,
    ONLY_APPROVER,
    PICK_A_TEAMMATE,
    ApplicationDetailSerializer,
    ApprovalCreateSerializer,
    ApprovalDecisionSerializer,
    ArchiveSerializer,
    CandidateNoteSerializer,
    CompanyPlacementSerializer,
    CompanyQueueSerializer,
    CvTextSerializer,
    DiscussionMessageCreateSerializer,
    FeedbackSerializer,
    FeedbackWriteSerializer,
    HireSerializer,
    InterviewCreateSerializer,
    NoteCreateSerializer,
    OfferSerializer,
    PipelineSerializer,
    PlacementReportSerializer,
    PlacementStartDateSerializer,
    RecruiterPlacementListSerializer,
    RevertSerializer,
    ReviewCountSerializer,
    ReviewItemSerializer,
    TeammateSerializer,
    WaitingApprovalSerializer,
)
from apps.hiring.workflow import (
    STAGE_MOVED,
    Action,
    StageConflict,
    archive,
    decide_approval,
    make_offer,
    mark_hired,
    move_forward,
    request_approval,
    schedule_interview,
    stage_actions,
)
from apps.jobs.access import can_view_job, jobs_visible_to
from apps.jobs.models import Job, JobAssignment
from apps.recruiters.access import IsApprovedRecruiter, approved_recruiter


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


class Conflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = STAGE_MOVED
    default_code = "stage_conflict"


@contextmanager
def conflicts_as_409() -> Iterator[None]:
    try:
        yield
    except (StageConflict, PlacementConflict) as error:
        raise Conflict(str(error)) from error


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


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_notes_list",
        responses=CandidateNoteSerializer(many=True),
    ),
    post=extend_schema(
        tags=["hiring"],
        operation_id="applications_notes_create",
        request=NoteCreateSerializer,
        responses={201: CandidateNoteSerializer},
    ),
)
class NotesView(APIView):
    def get(self, request: Request, pk: Any) -> Response:
        application = company_application_or_404(acting_user(request), pk)
        notes = application.company_notes.select_related("author")
        return Response(
            CandidateNoteSerializer(notes, many=True, context={"request": request}).data
        )

    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        application = company_application_or_404(user, pk)
        payload = NoteCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        note = CandidateNote.objects.create(
            application=application, author=user, body=payload.validated_data["body"]
        )
        return Response(
            CandidateNoteSerializer(note, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    delete=extend_schema(tags=["hiring"], operation_id="notes_destroy", responses={204: None})
)
class NoteDetailView(APIView):
    def delete(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        note = get_object_or_404(CandidateNote.objects.select_related("application__job"), pk=pk)
        if not can_view_job(user, note.application.job):
            raise Http404
        if note.author_id != user.pk:
            raise PermissionDenied(NOT_YOUR_NOTE)
        note.delete()
        return Response(status=status.HTTP_204_NO_CONTENT)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_feedback_list",
        responses=FeedbackSerializer(many=True),
    )
)
class FeedbackListView(APIView):
    def get(self, request: Request, pk: Any) -> Response:
        application = company_application_or_404(acting_user(request), pk)
        rows = (
            Feedback.objects.filter(interview__application=application)
            .select_related("interview", "author")
            .order_by("interview__round", "created_at")
        )
        return Response(FeedbackSerializer(rows, many=True, context={"request": request}).data)


@extend_schema_view(
    put=extend_schema(
        tags=["hiring"],
        operation_id="interviews_feedback_update",
        request=FeedbackWriteSerializer,
        responses=FeedbackSerializer,
    )
)
class InterviewFeedbackView(APIView):
    """Each teammate keeps one verdict per round; saving again replaces it."""

    def put(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        interview = get_object_or_404(Interview.objects.select_related("application__job"), pk=pk)
        if not can_view_job(user, interview.application.job):
            raise Http404
        payload = FeedbackWriteSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        feedback, _ = Feedback.objects.update_or_create(
            interview=interview, author=user, defaults=payload.validated_data
        )
        return Response(FeedbackSerializer(feedback, context={"request": request}).data)


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_messages_list",
        parameters=MESSAGE_PAGE_PARAMETERS,
        responses=DiscussionPageSerializer,
    ),
    post=extend_schema(
        tags=["hiring"],
        operation_id="applications_messages_create",
        request=DiscussionMessageCreateSerializer,
        responses={201: MessageSerializer},
    ),
)
class DiscussionView(WriteScopedThrottleMixin, APIView):
    """The candidate's chat thread seen from the candidate, with its id. Both sides can post."""

    throttle_scope = "chat_message"

    def get(self, request: Request, pk: Any) -> Response:
        application = shared_application_or_404(acting_user(request), pk)
        channel, _ = ensure_candidate_channel(application)
        page = message_page(request, channel)
        return Response({**page, "channel_id": channel.pk})

    def post(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        application = shared_application_or_404(user, pk)
        payload = DiscussionMessageCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        mentions = resolve_mentions(
            user, application.job, payload.validated_data.get("mentions", [])
        )
        client_id = (payload.validated_data.get("client_id") or "").strip() or None
        message = post_message(
            application,
            author=user,
            body=payload.validated_data["body"],
            mentions=mentions,
            client_id=client_id,
        )
        return Response(
            MessageSerializer(message, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_cv_inline_retrieve",
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
    )
)
class CvInlineView(APIView):
    """The submitted PDF for the in-page viewer; other formats have no inline view."""

    def get(self, request: Request, pk: Any) -> HttpResponseBase:
        application = shared_application_or_404(acting_user(request), pk)
        if cv_kind(application.cv_filename) != CvKind.PDF or not application.cv_file:
            raise Http404
        try:
            handle = application.cv_file.open("rb")
        except (FileNotFoundError, OSError) as error:
            raise Http404 from error
        response = file_response(
            request,
            handle,
            filename=application.cv_filename,
            content_type="application/pdf",
            inline=True,
        )
        # Opened straight in a tab, an uploaded PDF must not run with this origin's rights.
        response["Content-Security-Policy"] = "sandbox"
        return response


CV_TEXT_CACHE_TTL = 24 * 60 * 60


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"], operation_id="applications_cv_text_retrieve", responses=CvTextSerializer
    )
)
class CvTextView(APIView):
    """The CV's text layer: how a DOCX is shown. Empty for DOC files and scans."""

    throttle_scope = "cv_text"

    def get(self, request: Request, pk: Any) -> Response:
        application = shared_application_or_404(acting_user(request), pk)
        if not application.cv_file:
            raise Http404
        cache_key = f"cv_text:{application.pk}:{application.cv_file.name}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(CvTextSerializer({"text": cached}).data)
        try:
            with application.cv_file.open("rb") as handle:
                extracted = extract_text(handle)
        except (FileNotFoundError, OSError) as error:
            raise Http404 from error
        cache.set(cache_key, extracted, timeout=CV_TEXT_CACHE_TTL)
        return Response(CvTextSerializer({"text": extracted}).data)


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


def placement_status_filter(params: Any) -> str | None:
    wanted = params.get("status")
    if wanted and wanted != ENDED and wanted not in PlacementStatus.values:
        raise ValidationError({"status": [f"Unknown status '{wanted}'."]}, code="invalid_request")
    return cast("str | None", wanted or None)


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
        wanted = placement_status_filter(params)
        if wanted:
            placements = filter_by_status(placements, wanted, timezone.localdate())
        job = params.get("job")
        if job:
            try:
                placements = placements.filter(application__job_id=uuid.UUID(job))
            except ValueError as error:
                raise ValidationError(
                    {"job": ["Not a valid job id."]}, code="invalid_request"
                ) from error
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
        if wanted := params.get("job"):
            try:
                job_id = uuid.UUID(wanted)
            except ValueError as error:
                raise ValidationError(
                    {"job": ["Not a valid job id."]}, code="invalid_request"
                ) from error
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


PIPELINE_CAP = 1000
# The board has its own buttons for these two (ruling P5): rejecting happens in the deck, and
# asking for approval on the candidate page.
NOT_ON_THE_BOARD = frozenset({Action.ARCHIVE, Action.REQUEST_APPROVAL})


def pipeline_payload(user: User, job: Job) -> dict[str, Any]:
    """Every application of `job` and every headhunter on it, for the board (rulings P5, P6)."""
    now = timezone.now()
    applications = list(
        Application.objects.filter(job=job)
        .select_related("candidate", "recruiter", "duplicate_of__recruiter", "duplicate_of__job")
        .order_by("-submitted_at", "-id")[:PIPELINE_CAP]
    )
    rounds = Interview.objects.filter(application__job=job)
    has_rounds = set(rounds.values_list("application_id", flat=True))
    upcoming = set(rounds.filter(starts_at__gte=now).values_list("application_id", flat=True))
    visible_job_ids = visible_first_jobs(user, applications)
    # Only copies on jobs the caller sees: a hidden job's copy must not show on this card.
    first_submissions = set(
        Application.objects.filter(
            duplicate_of__job=job,
            job__company_id=job.company_id,
            job__in=jobs_visible_to(user),
        )
        .values_list("duplicate_of_id", flat=True)
        .distinct()
    )
    lanes = (
        JobAssignment.objects.filter(job=job, left_at__isnull=True)
        .select_related("recruiter")
        .order_by("recruiter__nickname", "pk")
    )
    recruiters = [
        {"id": lane.recruiter_id, "nickname": lane.recruiter.nickname, "current": True}
        for lane in lanes
    ]
    # A card whose headhunter left the job (or never had an assignment) still needs its lane.
    listed = {lane["id"] for lane in recruiters}
    former = {
        application.recruiter_id: application.recruiter.nickname
        for application in applications
        if application.recruiter_id not in listed
    }
    recruiters += [
        {"id": recruiter_id, "nickname": nickname, "current": False}
        for recruiter_id, nickname in sorted(former.items(), key=lambda item: (item[1], item[0]))
    ]
    return {
        "recruiters": recruiters,
        "applications": [
            {
                "id": application.pk,
                "candidate": {"full_name": application.candidate.full_name},
                "recruiter": {
                    "id": application.recruiter_id,
                    "nickname": application.recruiter.nickname,
                },
                "stage": application.stage,
                "stage_changed_at": application.stage_changed_at,
                "submitted_at": application.submitted_at,
                "is_duplicate": application.is_duplicate,
                "duplicate_owner": duplicate_owner(
                    application, user, visible_job_ids=visible_job_ids
                ),
                "is_first_submitter": application.pk in first_submissions,
                "duplicate_review_requested_at": application.duplicate_review_requested_at,
                "rejected_reason_code": application.rejected_reason_code,
                "rejected_reason": application.rejected_reason,
                "offer_expires_on": (
                    application.offer_expires_on if application.stage == Stage.OFFER else None
                ),
                "has_upcoming_interview": application.pk in upcoming,
                "actions": [
                    action
                    for action in stage_actions(
                        application.stage, has_rounds=application.pk in has_rounds
                    )
                    if action not in NOT_ON_THE_BOARD
                ],
            }
            for application in applications
        ],
    }


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"], operation_id="jobs_pipeline_retrieve", responses=PipelineSerializer
    )
)
class JobPipelineView(APIView):
    """All of a job's applications at once, not paginated: at most 1000, newest first."""

    def get(self, request: Request, pk: Any) -> Response:
        user = acting_user(request)
        job = get_object_or_404(jobs_visible_to(user), pk=pk)
        return Response(PipelineSerializer(pipeline_payload(user, job)).data)
