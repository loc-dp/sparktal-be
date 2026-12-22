from typing import cast

from django.db.models import QuerySet
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import generics
from rest_framework.permissions import BasePermission, IsAuthenticated
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User, UserKind
from apps.notifications.models import Notification
from apps.notifications.serializers import (
    MarkReadSerializer,
    NotificationSerializer,
    UnreadCountSerializer,
)
from apps.recruiters.access import approved_recruiter

TRUE_VALUES = {"true", "1"}


class IsActivePortalUser(BasePermission):
    """Company users, Sparktal staff, and approved recruiters; pending/rejected recruiters cannot
    read or mutate notifications."""

    def has_permission(self, request: Request, view: APIView) -> bool:
        user = request.user
        if not isinstance(user, User) or not user.is_authenticated:
            return False
        if user.kind == UserKind.RECRUITER:
            return approved_recruiter(user) is not None
        return True


def own_rows(request: Request) -> QuerySet[Notification]:
    """A user's feed is only ever their own rows; any other id is simply not found."""
    return Notification.objects.filter(user=cast(User, request.user))


def unread_count(request: Request) -> int:
    return own_rows(request).filter(read_at__isnull=True).count()


@extend_schema_view(
    get=extend_schema(
        tags=["notifications"],
        operation_id="notifications_list",
        parameters=[
            OpenApiParameter("unread", bool, description="Only the rows not read yet."),
        ],
    )
)
class NotificationListView(generics.ListAPIView[Notification]):
    """The caller's notifications, newest first."""

    permission_classes = (IsAuthenticated, IsActivePortalUser)
    serializer_class = NotificationSerializer

    def get_queryset(self) -> QuerySet[Notification]:
        rows = own_rows(self.request)
        if self.request.query_params.get("unread", "").lower() in TRUE_VALUES:
            rows = rows.filter(read_at__isnull=True)
        return rows


@extend_schema_view(
    get=extend_schema(
        tags=["notifications"],
        operation_id="notifications_unread_count_retrieve",
        responses=UnreadCountSerializer,
    )
)
class UnreadCountView(APIView):
    permission_classes = (IsAuthenticated, IsActivePortalUser)

    def get(self, request: Request) -> Response:
        return Response({"count": unread_count(request)})


@extend_schema_view(
    post=extend_schema(
        tags=["notifications"],
        operation_id="notifications_read_create",
        request=MarkReadSerializer,
        responses=UnreadCountSerializer,
    )
)
class MarkReadView(APIView):
    """Mark some rows (`ids`) or every row (`all`) read. Ids that are not the caller's are
    ignored. Answers with how many rows are still unread."""

    permission_classes = (IsAuthenticated, IsActivePortalUser)

    def post(self, request: Request) -> Response:
        serializer = MarkReadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        unread = own_rows(request).filter(read_at__isnull=True)
        if not serializer.validated_data["all"]:
            unread = unread.filter(pk__in=serializer.validated_data["ids"])
        unread.update(read_at=timezone.now())
        return Response({"count": unread_count(request)})
