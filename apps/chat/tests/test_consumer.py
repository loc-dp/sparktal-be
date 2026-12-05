import pytest
from channels.db import database_sync_to_async
from channels.routing import URLRouter
from channels.testing import WebsocketCommunicator
from django.contrib.auth.models import AnonymousUser
from rest_framework.test import APIClient

from apps.chat.events import group_name
from config.routing import websocket_urlpatterns

pytestmark = [pytest.mark.asyncio, pytest.mark.django_db(transaction=True)]
PATH = "/ws/events/"


def build_world(nickname: str = "NorthStar Talent") -> dict[str, object]:
    from apps.accounts.tests.factories import UserFactory
    from apps.chat.tests.factories import ChannelFactory
    from apps.companies.tests.factories import CompanyFactory, CompanyMembershipFactory
    from apps.jobs.tests.factories import JobFactory
    from apps.recruiters.tests.factories import RecruiterProfileFactory

    company = CompanyFactory()
    ta = UserFactory(kind="company", full_name="Trần Mai Anh")
    CompanyMembershipFactory(user=ta, company=company, role="talent_acquisition")
    recruiter = RecruiterProfileFactory(nickname=nickname)
    channel = ChannelFactory(job=JobFactory(company=company, created_by=ta), recruiter=recruiter)
    return {"ta": ta, "recruiter": recruiter, "channel": channel}


async def connect_as(user: object) -> WebsocketCommunicator:
    communicator = WebsocketCommunicator(URLRouter(websocket_urlpatterns), PATH)
    communicator.scope["user"] = user
    return communicator


async def test_anonymous_socket_is_closed_with_4401() -> None:
    communicator = await connect_as(AnonymousUser())
    connected, code = await communicator.connect()
    assert connected is False
    assert code == 4401


async def test_authenticated_socket_answers_ping_and_ignores_writes() -> None:
    world = await database_sync_to_async(build_world)()
    communicator = await connect_as(world["ta"])
    assert (await communicator.connect())[0] is True

    await communicator.send_json_to({"type": "ping"})
    assert await communicator.receive_json_from(timeout=2) == {"type": "pong"}
    await communicator.send_json_to({"type": "chat.message", "body": "injected"})
    assert await communicator.receive_nothing(timeout=0.25) is True
    await communicator.disconnect()


async def test_posted_message_reaches_both_sides_but_not_an_outsider() -> None:
    world = await database_sync_to_async(build_world)()
    outsider = await database_sync_to_async(build_world)("Outside Search")
    ta, recruiter, channel = world["ta"], world["recruiter"], world["channel"]

    ta_socket = await connect_as(ta)
    recruiter_socket = await connect_as(recruiter.user)
    outsider_socket = await connect_as(outsider["ta"])
    await ta_socket.connect()
    await recruiter_socket.connect()
    await outsider_socket.connect()

    def post() -> int:
        client = APIClient()
        client.force_login(recruiter.user)
        response = client.post(
            f"/api/v1/chat/channels/{channel.id}/messages",
            {"body": "Round 2 on 22/09 in the morning?"},
            format="multipart",
        )
        return response.status_code

    assert await database_sync_to_async(post)() == 201
    event = await ta_socket.receive_json_from(timeout=3)
    assert event["type"] == "chat.message"
    assert event["channel_id"] == str(channel.id)
    assert event["message"]["author_name"] == "NorthStar Talent"
    assert (await recruiter_socket.receive_json_from(timeout=3))["message"]["id"] == event[
        "message"
    ]["id"]
    assert await outsider_socket.receive_nothing(timeout=0.5) is True

    await ta_socket.disconnect()
    await recruiter_socket.disconnect()
    await outsider_socket.disconnect()


def build_candidate_thread() -> dict[str, object]:
    """One job with two headhunters on it; the first sent a CV, so it has a candidate thread."""
    from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
    from apps.chat.models import Channel
    from apps.jobs.tests.factories import JobAssignmentFactory

    world = build_world()
    job = world["channel"].job
    owner = world["recruiter"]
    rival = JobAssignmentFactory(job=job).recruiter
    application = ApplicationFactory(job=job, candidate=CandidateFactory(owner=owner))
    return {
        **world,
        "rival": rival,
        "thread": Channel.objects.get(application=application),
    }


async def test_event_reaches_job_viewers_and_the_recruiter_only() -> None:
    """A message in a candidate thread goes to the company side and its own headhunter; another
    headhunter on the same job gets nothing."""
    world = await database_sync_to_async(build_candidate_thread)()
    ta, recruiter, rival, thread = (world[k] for k in ("ta", "recruiter", "rival", "thread"))
    sockets = {
        "ta": await connect_as(ta),
        "owner": await connect_as(recruiter.user),
        "rival": await connect_as(rival.user),
    }
    for socket in sockets.values():
        assert (await socket.connect())[0] is True

    def post() -> int:
        client = APIClient()
        client.force_login(ta)
        return client.post(
            f"/api/v1/chat/channels/{thread.id}/messages",
            {"body": "Can he start in May?"},
            format="multipart",
        ).status_code

    assert await database_sync_to_async(post)() == 201
    for name in ("ta", "owner"):
        event = await sockets[name].receive_json_from(timeout=3)
        assert event["channel_id"] == str(thread.id)
        assert event["message"]["application"]["id"] == str(thread.application_id)
        assert event["message"]["kind"] == "user"
    assert await sockets["rival"].receive_nothing(timeout=0.5) is True
    for socket in sockets.values():
        await socket.disconnect()


def build_thread_with_teammates() -> dict[str, object]:
    """The candidate thread, plus two hiring managers in the TA's team: one the job lists, one
    it does not (spec 2026-12-05 §5.3)."""
    from apps.companies.tests.factories import CompanyMembershipFactory
    from apps.jobs.tests.factories import add_viewer

    world = build_candidate_thread()
    ta_membership = world["ta"].membership
    job = world["thread"].job

    def teammate() -> object:
        return CompanyMembershipFactory(
            company=ta_membership.company, role="hiring_manager", team=ta_membership.team
        ).user

    ticked, unticked = teammate(), teammate()
    add_viewer(job, ticked)
    return {**world, "ticked": ticked, "unticked": unticked}


async def test_event_skips_a_teammate_the_job_does_not_list() -> None:
    world = await database_sync_to_async(build_thread_with_teammates)()
    ta, thread = world["ta"], world["thread"]
    sockets = {name: await connect_as(world[name]) for name in ("ticked", "unticked")}
    for socket in sockets.values():
        assert (await socket.connect())[0] is True

    def post() -> int:
        client = APIClient()
        client.force_login(ta)
        return client.post(
            f"/api/v1/chat/channels/{thread.id}/messages",
            {"body": "Can he start in May?"},
            format="multipart",
        ).status_code

    assert await database_sync_to_async(post)() == 201
    event = await sockets["ticked"].receive_json_from(timeout=3)
    assert event["channel_id"] == str(thread.id)
    assert await sockets["unticked"].receive_nothing(timeout=0.5) is True
    for socket in sockets.values():
        await socket.disconnect()


async def test_a_message_in_a_general_channel_reaches_nobody() -> None:
    """An old general thread has no audience, so even a broadcast of one of its messages (no
    endpoint writes there any more) sends no socket event, to the company side or the headhunter
    who holds the job."""
    from apps.chat.events import broadcast_message
    from apps.chat.tests.factories import GeneralChannelFactory, MessageFactory

    world = await database_sync_to_async(build_world)()
    ta, recruiter, thread = world["ta"], world["recruiter"], world["channel"]

    def write_in_general() -> None:
        general = GeneralChannelFactory(job=thread.job, recruiter=recruiter)
        broadcast_message(MessageFactory(channel=general, author=recruiter.user, body="Hello"))

    sockets = [await connect_as(ta), await connect_as(recruiter.user)]
    for socket in sockets:
        assert (await socket.connect())[0] is True
    await database_sync_to_async(write_in_general)()
    for socket in sockets:
        assert await socket.receive_nothing(timeout=0.5) is True
        await socket.disconnect()


async def test_group_name_uses_uuid_hex() -> None:
    world = await database_sync_to_async(build_world)()
    assert group_name(world["ta"]) == f"user_{world['ta'].pk.hex}"


async def test_locking_an_account_closes_its_open_sockets() -> None:
    from apps.companies.members import set_locked

    world = await database_sync_to_async(build_world)()
    other = await database_sync_to_async(build_world)("Outside Search")
    ta_socket = await connect_as(world["ta"])
    other_socket = await connect_as(other["ta"])
    assert (await ta_socket.connect())[0] is True
    assert (await other_socket.connect())[0] is True

    def lock() -> None:
        set_locked(world["ta"].membership, locked=True)

    await database_sync_to_async(lock)()

    assert await ta_socket.receive_output(timeout=3) == {"type": "websocket.close", "code": 4401}
    await other_socket.send_json_to({"type": "ping"})
    assert await other_socket.receive_json_from(timeout=2) == {"type": "pong"}
    await other_socket.disconnect()
