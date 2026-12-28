from datetime import datetime
from typing import Any, cast

from django.db import IntegrityError, transaction
from django.db.models import Prefetch, QuerySet
from django.http import FileResponse, Http404
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import serializers, status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.models import User, UserKind
from apps.accounts.staff import is_sparktal_staff
from apps.chat.access import (
    can_access_channel,
    channels_listed_for,
    channels_visible_to,
    with_counterpart_read,
    with_unread_count,
)
from apps.chat.events import broadcast_message
from apps.chat.mentions import announce, mentionable
from apps.chat.models import Channel, ChannelRead, Message, MessageKind
from apps.chat.serializers import (
    LATEST_MESSAGE,
    ChannelSerializer,
    MentionableSerializer,
    MessageCreateSerializer,
    MessagePageSerializer,
    MessageSerializer,
    ReadResultSerializer,
    ReadSerializer,
)
from apps.core.http import content_disposition
from apps.core.throttling import WriteScopedThrottleMixin
from apps.hiring.discussion import post_system_message

# Stored in English, like every system line; the frontend translates it.
OPS_JOINED = "Sparktal Ops joined"
MAX_PAGE = 50
DEFAULT_PAGE = 30
CHANNEL_QS_HINTS = ("job", "job__company", "recruiter", "application__candidate")
MESSAGE_QS_HINTS = ("author", "author__recruiter", "application", "application__candidate")


def get_channel_or_404(request: Request, pk: Any) -> Channel:
    channel = Channel.objects.filter(pk=pk).select_related(*CHANNEL_QS_HINTS).first()
    if channel is None or not can_access_channel(cast(User, request.user), channel):
        raise Http404
    return channel


MESSAGE_PAGE_PARAMETERS = [
    OpenApiParameter("before", OpenApiTypes.DATETIME, description="Return older messages."),
    OpenApiParameter(
        "limit",
        OpenApiTypes.INT,
        description=f"1–{MAX_PAGE}, default {DEFAULT_PAGE}.",
    ),
]


def page_limit(request: Request) -> int:
    raw = request.query_params.get("limit")
    if raw is None:
        return DEFAULT_PAGE
    try:
        value = int(raw)
    except ValueError as error:
        raise serializers.ValidationError(
            {"limit": ["Enter a whole number."]}, code="invalid_request"
        ) from error
    if not 1 <= value <= MAX_PAGE:
        raise serializers.ValidationError(
            {"limit": [f"limit must be between 1 and {MAX_PAGE}."]}, code="invalid_request"
        )
    return value


def counterpart_read_at(channel: Channel, user: User) -> datetime | None:
    """When the other side last opened `channel`, for `user` (see `with_counterpart_read`)."""
    row = with_counterpart_read(Channel.objects.filter(pk=channel.pk), user).get()
    return cast(datetime | None, getattr(row, "counterpart_read_at"))  # noqa: B009


def message_page(request: Request, channel: Channel) -> dict[str, Any]:
    """One window of the thread's messages, oldest first, whether older ones exist, and when the
    other side last read the thread."""
    queryset = channel.messages.all()
    limit = page_limit(request)
    queryset = queryset.select_related(*MESSAGE_QS_HINTS)
    before = request.query_params.get("before")
    if before:
        parsed = serializers.DateTimeField().to_internal_value(before)
        queryset = queryset.filter(created_at__lt=parsed)
    window = list(queryset.order_by("-created_at", "-id")[: limit + 1])
    page = list(reversed(window[:limit]))
    return {
        "results": MessageSerializer(page, many=True, context={"request": request}).data,
        "has_more": len(window) > limit,
        "counterpart_read_at": counterpart_read_at(channel, cast(User, request.user)),
    }


def channel_rows(queryset: QuerySet[Channel], user: User) -> QuerySet[Channel]:
    """What a `ChannelSerializer` row needs: the unread count, the related rows and the newest
    message of each channel, all in bulk. The list and the single-thread view share it, so a
    thread counts the same wherever it shows."""
    newest = Message.objects.select_related("author", "author__recruiter").order_by(
        "-created_at", "-id"
    )
    return (
        with_counterpart_read(with_unread_count(queryset, user), user)
        .select_related(*CHANNEL_QS_HINTS)
        .prefetch_related(Prefetch("messages", queryset=newest[:1], to_attr=LATEST_MESSAGE))
    )


@extend_schema_view(
    get=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_list",
        responses=ChannelSerializer(many=True),
    )
)
class ChannelListView(APIView):
    """The threads a person has written in. A thread with only system lines is not listed; open
    it by id."""

    def get(self, request: Request) -> Response:
        user = cast(User, request.user)
        queryset = channel_rows(channels_listed_for(user), user)
        return Response(ChannelSerializer(queryset, many=True, context={"request": request}).data)


@extend_schema_view(
    get=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_retrieve",
        responses=ChannelSerializer,
    )
)
class ChannelRetrieveView(APIView):
    """One thread by id, listed or not, for anyone who may open it."""

    def get(self, request: Request, pk: Any) -> Response:
        user = cast(User, request.user)
        row = channel_rows(channels_visible_to(user).filter(pk=pk), user).first()
        if row is None:
            raise Http404
        return Response(ChannelSerializer(row, context={"request": request}).data)


def announce_ops_joined(channel: Channel) -> None:
    """The first time ops writes in a thread, put the "Sparktal Ops joined" line before it, so
    both sides see who arrived. The channel row is locked, so two first posts make one line."""
    locked = Channel.objects.select_for_update().get(pk=channel.pk)
    ops_wrote = Message.objects.filter(
        channel=locked, kind=MessageKind.USER, author__kind=UserKind.STAFF
    ).exists()
    if not ops_wrote and locked.application is not None:
        post_system_message(locked.application, OPS_JOINED)


@extend_schema_view(
    get=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_messages_list",
        parameters=MESSAGE_PAGE_PARAMETERS,
        responses=MessagePageSerializer,
    ),
    post=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_messages_create",
        request={"multipart/form-data": MessageCreateSerializer},
        responses={201: MessageSerializer},
    ),
)
class ChannelMessagesView(WriteScopedThrottleMixin, APIView):
    throttle_scope = "chat_message"

    def get(self, request: Request, pk: Any) -> Response:
        channel = get_channel_or_404(request, pk)
        return Response(message_page(request, channel))

    def post(self, request: Request, pk: Any) -> Response:
        channel = get_channel_or_404(request, pk)
        serializer = MessageCreateSerializer(
            data=request.data, context={"request": request, "channel": channel}
        )
        serializer.is_valid(raise_exception=True)
        client_id = (serializer.validated_data.get("client_id") or "").strip() or None
        with transaction.atomic():
            if is_sparktal_staff(request.user):
                announce_ops_joined(channel)
            message = serializer.save()
            if client_id:
                message._client_id = client_id  # type: ignore[attr-defined]
            # The message reaches the sockets before the notification about it does.
            transaction.on_commit(lambda: broadcast_message(message), robust=True)
            announce(message, channel)
        return Response(
            MessageSerializer(message, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    get=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_mentionable_list",
        responses=MentionableSerializer(many=True),
    )
)
class ChannelMentionableView(APIView):
    """The company people a message in this thread may @-mention: those who can see the job,
    but not the caller. Ops never shows up. A headhunter cannot mention, so gets a 404."""

    def get(self, request: Request, pk: Any) -> Response:
        user = cast(User, request.user)
        channel = get_channel_or_404(request, pk)
        if user.kind == UserKind.RECRUITER:
            raise Http404
        return Response(
            MentionableSerializer(mentionable(channel.job, excluding=user), many=True).data
        )


@extend_schema_view(
    post=extend_schema(
        tags=["chat"],
        operation_id="chat_channels_read_create",
        request=ReadSerializer,
        responses=ReadResultSerializer,
    )
)
class ChannelReadView(APIView):
    def post(self, request: Request, pk: Any) -> Response:
        channel = get_channel_or_404(request, pk)
        serializer = ReadSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        now = timezone.now()
        requested = serializer.validated_data.get("last_read_at")
        moment = min(requested, now) if requested is not None else now
        user = cast(User, request.user)
        with transaction.atomic():
            try:
                marker, created = ChannelRead.objects.get_or_create(
                    channel=channel, user=user, defaults={"last_read_at": moment}
                )
            except IntegrityError:
                marker = ChannelRead.objects.get(channel=channel, user=user)
                created = False
            if not created:
                updated = ChannelRead.objects.filter(pk=marker.pk, last_read_at__lt=moment).update(
                    last_read_at=moment
                )
                if updated:
                    marker.last_read_at = moment
                else:
                    marker.refresh_from_db(fields=["last_read_at"])
        fresh = with_unread_count(Channel.objects.filter(pk=channel.pk), user).get()
        unread_count = cast(Any, fresh).unread_count
        return Response({"last_read_at": marker.last_read_at, "unread_count": unread_count})


@extend_schema_view(
    get=extend_schema(
        tags=["chat"],
        operation_id="chat_messages_attachment_retrieve",
        responses={(200, "application/octet-stream"): OpenApiTypes.BINARY},
    )
)
class MessageAttachmentView(APIView):
    def get(self, request: Request, pk: Any) -> FileResponse:
        message = (
            Message.objects.filter(pk=pk)
            .select_related("channel", "channel__job", "channel__recruiter")
            .first()
        )
        if message is None or not message.attachment:
            raise Http404
        if not can_access_channel(cast(User, request.user), message.channel):
            raise Http404
        try:
            handle = message.attachment.open("rb")
        except (FileNotFoundError, OSError) as error:
            raise Http404 from error
        response = FileResponse(handle, content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition(
            message.attachment_name or "attachment"
        )
        response["X-Content-Type-Options"] = "nosniff"
        return response
