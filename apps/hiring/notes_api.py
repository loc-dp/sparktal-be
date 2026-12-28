"""What the company writes about a candidate: notes and interview feedback."""

from typing import Any

from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import PermissionDenied
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.hiring.access import company_application_or_404
from apps.hiring.api import acting_user
from apps.hiring.models import CandidateNote, Feedback, Interview
from apps.hiring.serializers import (
    NOT_YOUR_NOTE,
    CandidateNoteSerializer,
    FeedbackSerializer,
    FeedbackWriteSerializer,
    NoteCreateSerializer,
)
from apps.jobs.access import can_view_job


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
