"""A candidate's discussion thread, for the company and the recruiter alike."""

from typing import Any

from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.chat.api import MESSAGE_PAGE_PARAMETERS, message_page
from apps.chat.mentions import resolve_mentions
from apps.chat.posting import ensure_candidate_channel, post_message
from apps.chat.serializers import DiscussionPageSerializer, MessageSerializer
from apps.core.throttling import WriteScopedThrottleMixin
from apps.hiring.access import shared_application_or_404
from apps.hiring.api import acting_user
from apps.hiring.serializers import DiscussionMessageCreateSerializer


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
        channel, _ = ensure_candidate_channel(application)
        message = post_message(
            channel,
            author=user,
            body=payload.validated_data["body"],
            mentions=mentions,
            client_id=client_id,
        )
        return Response(
            MessageSerializer(message, context={"request": request}).data,
            status=status.HTTP_201_CREATED,
        )
