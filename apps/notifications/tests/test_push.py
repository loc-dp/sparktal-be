import pytest
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator

from apps.accounts.models import User
from apps.notifications.kinds import NotificationKind
from apps.notifications.models import Notification
from apps.notifications.services import notify, retract
from apps.notifications.tests.factories import NotificationFactory, make_user
from config.routing import websocket_urlpatterns

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]


async def connect_as(user: User) -> WebsocketCommunicator:
    communicator = WebsocketCommunicator(URLRouter(websocket_urlpatterns), "/ws/events/")
    communicator.scope["user"] = user
    assert (await communicator.connect())[0] is True
    return communicator


async def test_push_reaches_user_group() -> None:
    reader, bystander = await database_sync_to_async(lambda: (make_user(), make_user()))()
    reader_socket = await connect_as(reader)
    bystander_socket = await connect_as(bystander)

    await database_sync_to_async(notify)(
        [reader], NotificationKind.NEW_CV, {"candidate_name": "Quân"}, dedupe_key="cv:1"
    )

    event = await reader_socket.receive_json_from(timeout=3)
    row = await database_sync_to_async(Notification.objects.get)(user=reader)
    assert event == {
        "type": "notification",
        "notification": {
            "id": str(row.pk),
            "kind": "new_cv",
            "payload": {"candidate_name": "Quân"},
            "dedupe_key": "cv:1",
            "created_at": event["notification"]["created_at"],
            "read_at": None,
        },
    }
    assert await bystander_socket.receive_nothing(timeout=0.5) is True
    await reader_socket.disconnect()
    await bystander_socket.disconnect()


async def test_a_collapsed_row_is_pushed_again_with_its_count() -> None:
    user = await database_sync_to_async(make_user)()
    socket = await connect_as(user)
    for _ in range(2):
        await database_sync_to_async(notify)(
            [user], NotificationKind.NEW_MESSAGE, {}, dedupe_key="chat:1", collapse=True
        )
    counts = [
        (await socket.receive_json_from(timeout=3))["notification"]["payload"]["count"]
        for _ in range(2)
    ]
    assert counts == [1, 2]
    await socket.disconnect()


async def test_a_duplicate_key_pushes_nothing() -> None:
    user = await database_sync_to_async(make_user)()
    await database_sync_to_async(NotificationFactory)(user=user, dedupe_key="cv:1")
    socket = await connect_as(user)
    await database_sync_to_async(notify)([user], NotificationKind.NEW_CV, {}, dedupe_key="cv:1")
    assert await socket.receive_nothing(timeout=0.5) is True
    await socket.disconnect()


async def test_retract_pushes_to_the_owner() -> None:
    owner, other = await database_sync_to_async(lambda: (make_user(), make_user()))()
    await database_sync_to_async(NotificationFactory)(user=owner, dedupe_key="stage:7")
    owner_socket = await connect_as(owner)
    other_socket = await connect_as(other)

    removed = await database_sync_to_async(lambda: retract(dedupe_key="stage:7"))()

    assert removed == 1
    assert await owner_socket.receive_json_from(timeout=3) == {
        "type": "notification.retracted",
        "dedupe_key": "stage:7",
    }
    assert await other_socket.receive_nothing(timeout=0.5) is True
    await owner_socket.disconnect()
    await other_socket.disconnect()
