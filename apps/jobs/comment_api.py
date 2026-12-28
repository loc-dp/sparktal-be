"""A job's Q&A thread, for the company and its headhunters."""

from typing import Any

from django.http import Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.utils import extend_schema
from rest_framework import status
from rest_framework.exceptions import ParseError
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.throttling import BaseThrottle
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.jobs.api_common import _actor, _user
from apps.jobs.comment_serializers import (
    JobCommentCreateSerializer,
    JobCommentSerializer,
    JobCommentThreadSerializer,
)
from apps.jobs.comments import (
    CANNOT_REPLY,
    VISIBLE,
    CommentRejected,
    add_comment,
    can_delete_own,
    can_hide_comments,
    can_read_comments,
    can_write_comments,
    delete_comment,
    hide_comment,
    visible_comments,
)
from apps.jobs.models import Job, JobComment


def _comment_context(user: User, job: Job) -> dict[str, Any]:
    """What `JobCommentSerializer` needs about the viewer, worked out once per request."""
    return {
        "viewer": user,
        "company_name": job.company.name,
        "may_delete": can_delete_own(user, job),
    }


class JobCommentListCreateView(APIView):
    """A job's Q&A thread. A job the caller cannot read is a 404, here and on every
    comment route; the rules in `apps.jobs.comments` assume that was already checked."""

    throttle_scope = "job_comment"

    def get_throttles(self) -> list[BaseThrottle]:
        # Only writing is limited; reading the thread is not.
        return super().get_throttles() if self.request.method == "POST" else []

    def get_job(self, pk: str) -> Job:
        job = get_object_or_404(Job.objects.select_related("company"), pk=pk)
        if not can_read_comments(_user(self), job):
            raise Http404
        return job

    @extend_schema(
        tags=["jobs"], operation_id="jobs_comments_list", responses=JobCommentThreadSerializer
    )
    def get(self, request: Request, pk: str) -> Response:
        user, job = _actor(self), self.get_job(pk)
        thread = {
            "can_write": can_write_comments(user, job),
            "can_hide": can_hide_comments(user, job),
            "comments": visible_comments(job),
        }
        return Response(
            JobCommentThreadSerializer(thread, context=_comment_context(user, job)).data
        )

    @extend_schema(
        tags=["jobs"],
        operation_id="jobs_comments_create",
        request=JobCommentCreateSerializer,
        responses={201: JobCommentSerializer},
    )
    def post(self, request: Request, pk: str) -> Response:
        user, job = _actor(self), self.get_job(pk)
        form = JobCommentCreateSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        parent: JobComment | None = None
        if form.validated_data["parent"] is not None:
            parent = JobComment.objects.filter(pk=form.validated_data["parent"], job=job).first()
            if parent is None:
                raise ParseError(CANNOT_REPLY)
        try:
            comment = add_comment(job, user, form.validated_data["body"], parent=parent)
        except CommentRejected as exc:
            raise ParseError(str(exc)) from exc
        return Response(
            JobCommentSerializer(comment, context=_comment_context(user, job)).data,
            status=status.HTTP_201_CREATED,
        )


class JobCommentActionView(APIView):
    """A comment still shown, on a job the caller can read; anything else is a 404."""

    def get_comment(self, pk: str) -> JobComment:
        comment = get_object_or_404(
            JobComment.objects.filter(VISIBLE).select_related("job", "parent"), pk=pk
        )
        # A reply goes out of view with its parent, so it is as gone as the parent is.
        parent = comment.parent
        if parent is not None and (parent.hidden_at or parent.deleted_at):
            raise Http404
        if not can_read_comments(_user(self), comment.job):
            raise Http404
        return comment


class JobCommentDetailView(JobCommentActionView):
    @extend_schema(tags=["jobs"], operation_id="job_comments_destroy", responses={204: None})
    def delete(self, request: Request, pk: str) -> Response:
        delete_comment(self.get_comment(pk), _actor(self))
        return Response(status=status.HTTP_204_NO_CONTENT)


class JobCommentHideView(JobCommentActionView):
    @extend_schema(
        tags=["jobs"], operation_id="job_comments_hide_create", request=None, responses={204: None}
    )
    def post(self, request: Request, pk: str) -> Response:
        hide_comment(self.get_comment(pk), _actor(self))
        return Response(status=status.HTTP_204_NO_CONTENT)
