import json
from typing import Any

from asgiref.sync import async_to_sync
from channels.layers import get_channel_layer
from rest_framework.renderers import JSONRenderer

from apps.accounts.models import User
from apps.chat.access import channel_audience
from apps.chat.models import Message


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
        push_to_user(user, payload)


def close_sockets(user: User) -> None:
    """Close every events socket `user` has open, as when it connects signed out (4401).

    A socket checks who is signed in only when it connects, so a locked account would keep one
    open until it dropped. Call it after the lock is committed: a reconnect is then refused.
    """
    layer = get_channel_layer()
    if layer is None:
        return
    async_to_sync(layer.group_send)(group_name(user), {"type": "session.end"})
