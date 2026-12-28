import json
import logging
from typing import Any

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from redis import exceptions as redis_exceptions
from rest_framework.renderers import JSONRenderer

from apps.accounts.models import User
from apps.chat.access import channel_audience
from apps.chat.models import Message

logger = logging.getLogger(__name__)

# A queued push older than this is dropped: the client reads the row when it next loads.
PUSH_EXPIRES_SECONDS = 300

# The channel layer's Redis cannot be reached, so the next push would only wait and fail too.
LAYER_UNREACHABLE = (OSError, redis_exceptions.ConnectionError, redis_exceptions.TimeoutError)


def group_name(user: User) -> str:
    return f"user_{user.pk.hex}"


def message_event(message: Message, *, client_id: str | None = None) -> dict[str, Any]:
    from apps.chat.serializers import MessageSerializer

    serialized = json.loads(JSONRenderer().render(MessageSerializer(message).data))
    resolved_client_id = client_id or getattr(message, "_client_id", None)
    payload: dict[str, Any] = {
        "type": "chat.message",
        "channel_id": str(message.channel_id),
        "message": serialized,
    }
    if resolved_client_id:
        payload["client_id"] = resolved_client_id
    return payload


def push_to_user(user: User, payload: dict[str, Any]) -> None:
    """Send `payload` to every socket `user` has open. It must already be JSON-safe."""
    layer = get_channel_layer()
    if layer is None:
        return
    async_to_sync(layer.group_send)(group_name(user), {"type": "event.push", "payload": payload})


def broadcast_message(message: Message, *, client_id: str | None = None) -> None:
    payload = message_event(message, client_id=client_id)
    for user in channel_audience(message.channel):
        try:
            push_to_user(user, payload)
        except LAYER_UNREACHABLE:
            raise
        except Exception:
            logger.exception("Could not push message %s to user %s", message.pk, user.pk)


def queue_broadcast(message: Message) -> None:
    """Hand the fan-out to the `io` worker; push from here only if the broker is down."""
    from apps.chat.tasks import broadcast_message_task

    client_id = getattr(message, "_client_id", None)
    try:
        broadcast_message_task.apply_async(
            args=(str(message.pk), client_id), expires=PUSH_EXPIRES_SECONDS, retry=False
        )
    except Exception:
        logger.exception("Could not queue the fan-out of message %s", message.pk)
        try:
            broadcast_message(message, client_id=client_id)
        except LAYER_UNREACHABLE:
            logger.exception("Redis does not answer: message %s not pushed to all", message.pk)


def close_sockets(user: User) -> None:
    """Close every events socket `user` has open, as when it connects signed out (4401).

    A socket checks who is signed in only when it connects, so a locked account would keep one
    open until it dropped. Call it after the lock is committed: a reconnect is then refused.
    """
    layer = get_channel_layer()
    if layer is None:
        return
    async_to_sync(layer.group_send)(group_name(user), {"type": "session.end"})
