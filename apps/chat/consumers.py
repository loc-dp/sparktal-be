from typing import Any

from channels.db import database_sync_to_async
from channels.generic.websocket import AsyncJsonWebsocketConsumer

from apps.accounts.models import User, UserKind
from apps.recruiters.models import RecruiterProfile, RecruiterStatus

UNAUTHENTICATED_CLOSE_CODE = 4401


def _is_allowed_socket_user(user: User) -> bool:
    if not user.is_active:
        return False
    if user.kind == UserKind.RECRUITER:
        return RecruiterProfile.objects.filter(user=user, status=RecruiterStatus.APPROVED).exists()
    return True


class EventsConsumer(AsyncJsonWebsocketConsumer):  # type: ignore[misc]
    group: str | None = None

    async def connect(self) -> None:
        user = self.scope.get("user")
        if (
            user is None
            or not user.is_authenticated
            or not await database_sync_to_async(_is_allowed_socket_user)(user)
        ):
            await self.close(code=UNAUTHENTICATED_CLOSE_CODE)
            return
        self.group = f"user_{user.pk.hex}"
        await self.channel_layer.group_add(self.group, self.channel_name)
        await self.accept()

    async def disconnect(self, code: int) -> None:
        if self.group is not None:
            await self.channel_layer.group_discard(self.group, self.channel_name)

    async def receive_json(self, content: Any, **kwargs: Any) -> None:
        if isinstance(content, dict) and content.get("type") == "ping":
            await self.send_json({"type": "pong"})

    async def event_push(self, event: dict[str, Any]) -> None:
        await self.send_json(event["payload"])

    async def session_end(self, event: dict[str, Any]) -> None:
        # The account was locked: same close code as connecting signed out.
        await self.close(code=UNAUTHENTICATED_CLOSE_CODE)
