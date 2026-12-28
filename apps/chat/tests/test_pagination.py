# mypy: disable-error-code="no-untyped-def"
"""The chat list a page at a time, and the unread count over every listed thread."""

from base64 import b64encode
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from unittest import mock

import pytest
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from apps.accounts.models import User
from apps.chat.access import channels_listed_for, with_unread_count
from apps.chat.models import Channel, ChannelRead, Message, MessageKind
from apps.chat.pagination import ChannelCursorPagination
from apps.chat.tasks import broadcast_message_task
from apps.chat.tests.factories import ChannelFactory, GeneralChannelFactory, MessageFactory
from apps.companies.models import Company
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

CHANNELS = "/api/v1/chat/channels"
UNREAD = "/api/v1/chat/unread-count"
START = datetime(2026, 3, 1, 9, 0, tzinfo=UTC)


def _at(minutes: int) -> datetime:
    return START + timedelta(minutes=minutes)


def _listed(job: Job, recruiter: RecruiterProfile, at: datetime) -> Channel:
    """A thread somebody wrote in, whose newest activity is `at`."""
    channel = cast(Channel, ChannelFactory(job=job, recruiter=recruiter))
    MessageFactory(channel=channel, author=recruiter.user)
    Channel.objects.filter(pk=channel.pk).update(last_message_at=at)
    return channel


def _ids(*channels: Channel) -> list[str]:
    return [str(channel.pk) for channel in channels]


def _page(client: APIClient, url: str) -> dict[str, Any]:
    response = client.get(url)
    assert response.status_code == 200, response.content
    body = response.json()
    assert set(body) == {"next", "previous", "results"}
    return cast(dict[str, Any], body)


def _walk(client: APIClient, url: str, link: str = "next") -> list[list[str]]:
    """The ids of each page from `url`, following `next` (or `previous`) to its end."""
    pages: list[list[str]] = []
    following: str | None = url
    while following:
        body = _page(client, following)
        pages.append([row["id"] for row in body["results"]])
        following = body[link]
        assert len(pages) <= 30, "the cursor does not come to an end"
    return pages


def _flat(pages: list[list[str]]) -> list[str]:
    return [row for page in pages for row in page]


def test_no_paging_parameter_returns_the_bare_array(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    older = _listed(job, recruiter_profile, _at(1))
    newer = _listed(job, recruiter_profile, _at(2))
    client = client_for(company_ta)

    body = client.get(CHANNELS).json()

    assert [row["id"] for row in body] == _ids(newer, older)
    assert [row["unread_count"] for row in body] == [1, 1]
    # Either parameter alone asks for the paged shape.
    for query in ("page_size=30", "cursor="):
        page = _page(client, f"{CHANNELS}?{query}")
        assert page["results"] == body, query
        assert page["next"] is None
        assert page["previous"] is None


def test_cursor_walks_every_thread_once(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    # Made in an order that is not the order of their activity.
    made = {at: _listed(job, recruiter_profile, _at(at)) for at in (3, 1, 5, 2, 4)}
    client = client_for(company_ta)

    pages = _walk(client, f"{CHANNELS}?page_size=2")

    assert pages == [_ids(made[5], made[4]), _ids(made[3], made[2]), _ids(made[1])]
    # And back again from the last page.
    last = _page(client, f"{CHANNELS}?page_size=2")
    while last["next"]:
        last = _page(client, last["next"])
    assert _walk(client, last["previous"], "previous") == [pages[1], pages[0]]


def test_a_thread_without_a_timestamp_is_placed_by_creation(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    now = datetime.now(UTC)
    older = _listed(job, recruiter_profile, now - timedelta(days=1))
    silent = _listed(job, recruiter_profile, now)
    newer = _listed(job, recruiter_profile, now + timedelta(days=1))
    Channel.objects.filter(pk=silent.pk).update(last_message_at=None)

    pages = _walk(client_for(company_ta), f"{CHANNELS}?page_size=1")

    assert _flat(pages) == _ids(newer, silent, older)


@pytest.mark.parametrize("page_size", [1, 2, 3, 4])
def test_threads_active_at_the_same_moment_are_neither_repeated_nor_lost(
    client_for,
    company_ta: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
    page_size: int,
) -> None:
    newest = _listed(job, recruiter_profile, _at(9))
    tied = [_listed(job, recruiter_profile, _at(5)) for _ in range(7)]
    oldest = _listed(job, recruiter_profile, _at(1))

    client = client_for(company_ta)
    body = _page(client, f"{CHANNELS}?page_size={page_size}")
    pages = [[row["id"] for row in body["results"]]]
    while body["next"]:
        body = _page(client, body["next"])
        pages.append([row["id"] for row in body["results"]])
    backwards = _walk(client, body["previous"], "previous")

    # Equal moments are ordered by id, newest id first.
    expected = [*_ids(newest), *sorted(_ids(*tied), reverse=True), *_ids(oldest)]
    assert _flat(pages) == expected
    # And back again from the last page.
    assert [*_flat(backwards[::-1]), *pages[-1]] == expected


def test_a_thread_nobody_wrote_in_stays_unlisted(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    written = _listed(job, recruiter_profile, _at(1))
    silent = ChannelFactory(job=job, recruiter=recruiter_profile)
    MessageFactory(channel=silent, author=None, kind=MessageKind.SYSTEM, body="submitted")
    client = client_for(company_ta)

    assert _flat(_walk(client, f"{CHANNELS}?page_size=1")) == _ids(written)
    assert client.get(UNREAD).json() == {"unread": 1}


def test_a_message_between_pages_never_repeats_a_row(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile
) -> None:
    made = {at: _listed(job, recruiter_profile, _at(at)) for at in range(1, 6)}
    client = client_for(company_ta)
    first = _page(client, f"{CHANNELS}?page_size=2")
    seen = [row["id"] for row in first["results"]]
    assert seen == _ids(made[5], made[4])

    # One thread already shown and one not yet reached both jump to the top.
    MessageFactory(channel=made[4], author=recruiter_profile.user)
    MessageFactory(channel=made[1], author=recruiter_profile.user)
    seen += _flat(_walk(client, first["next"]))

    # The one that jumped ahead of the cursor belongs to the first page now, not to a later one.
    assert seen == _ids(made[5], made[4], made[3], made[2])


def _cursor(tokens: str) -> str:
    return b64encode(tokens.encode()).decode()


@pytest.mark.parametrize(
    "cursor",
    [
        "abc",  # not base64
        "%25%25%25",
        "%C3%A9",  # not ASCII
        _cursor("hello"),  # says nothing a cursor says
        _cursor("o=abc"),
        _cursor("o=-1"),
        _cursor("r=x"),
        _cursor("p="),
        _cursor("p=yesterday"),
        _cursor("p=2026-13-45 00:00:00+00:00"),
        _cursor("p=2026-01-01 00:00:00"),  # no time zone
        # A cursor is always written in UTC. Postgres refuses an offset past +-15:59.
        _cursor("p=2026-01-01 00:00:00%2B23:00"),
        _cursor("p=2026-01-01 00:00:00-16:00"),
        _cursor("p=2026-01-01 00:00:00%2B07:00"),
        _cursor("p=0001-01-01 00:00:00%2B14:00"),
    ],
)
def test_an_invalid_cursor_is_refused_with_a_code(
    client_for, company_ta: User, job: Job, recruiter_profile: RecruiterProfile, cursor: str
) -> None:
    _listed(job, recruiter_profile, _at(1))

    response = client_for(company_ta).get(f"{CHANNELS}?cursor={cursor}")

    assert response.status_code == 404, response.content
    assert response.json() == {"detail": "Invalid cursor", "code": "not_found"}


@pytest.mark.parametrize("moment", ["0001-01-01 00:00:00+00:00", "9999-12-31 23:59:59+00:00"])
def test_a_cursor_at_the_edge_of_time_does_not_crash(
    client_for,
    company_ta: User,
    job: Job,
    recruiter_profile: RecruiterProfile,
    moment: str,
) -> None:
    _listed(job, recruiter_profile, _at(1))
    cursor = _cursor(f"p={moment.replace('+', '%2B')}")

    assert client_for(company_ta).get(f"{CHANNELS}?cursor={cursor}").status_code == 200


@pytest.mark.parametrize(
    ("query", "size"),
    [("cursor=", 30), ("page_size=2", 2), ("page_size=500", 100), ("page_size=0", 30)],
)
def test_page_size_is_30_and_at_most_100(query: str, size: int) -> None:
    request = Request(APIRequestFactory().get(f"{CHANNELS}?{query}"))

    assert ChannelCursorPagination().get_page_size(request) == size


# --- Unread.


def _say(channel: Channel, minutes: int, author: User | None) -> None:
    """A line written `minutes` after START: a person's text, or without an author a system line."""
    kind = MessageKind.SYSTEM if author is None else MessageKind.USER
    message = cast(Message, MessageFactory(channel=channel, author=author, kind=kind))
    Message.objects.filter(pk=message.pk).update(created_at=_at(minutes))


def _read(channel: Channel, user: User, minutes: int) -> None:
    ChannelRead.objects.create(channel=channel, user=user, last_read_at=_at(minutes))


def test_grouped_unread_matches_per_row_count(
    client_for,
    company: Company,
    company_admin: User,
    company_ta: User,
    company_hm: User,
    staff_user: User,
    recruiter_profile: RecruiterProfile,
    pending_recruiter_user: User,
) -> None:
    """Every role. The numbers are written out, and the paged list, the old list, the per-row
    annotation and the count endpoint must all give them."""
    shared = JobFactory(company=company, created_by=company_ta, team=company_hm.membership.team)
    tas_own = JobFactory(company=company, created_by=company_ta)
    rival = cast(RecruiterProfile, RecruiterProfileFactory())
    me = recruiter_profile.user

    def thread(job: Job, recruiter: RecruiterProfile) -> Channel:
        return cast(Channel, ChannelFactory(job=job, recruiter=recruiter))

    never_opened = thread(shared, recruiter_profile)
    for minutes, author in ((1, me), (2, company_ta), (3, me)):
        _say(never_opened, minutes, author)

    # System lines before the first text are backstory; the one after it is news.
    backstory = thread(shared, rival)
    for minutes, author in ((0, None), (1, None), (2, rival.user), (3, None)):
        _say(backstory, minutes, author)

    # Everybody's own text, on both sides of their read markers.
    own = thread(tas_own, recruiter_profile)
    for minutes, author in (
        (1, me),
        (2, company_ta),
        (3, company_admin),
        (4, staff_user),
        (5, None),
        (6, company_ta),
    ):
        _say(own, minutes, author)
    _read(own, company_ta, 0)
    _read(own, company_admin, 3)
    _read(own, me, 2)

    # A system line and two texts written at the very same moment, then one more text.
    same_moment = thread(tas_own, rival)
    for minutes, author in ((1, None), (1, rival.user), (1, company_ta), (2, rival.user)):
        _say(same_moment, minutes, author)
    _read(same_moment, company_admin, 1)

    # Neither is listed, so neither counts.
    _say(thread(shared, recruiter_profile), 1, None)
    _say(
        cast(Channel, GeneralChannelFactory(job=shared, recruiter=recruiter_profile)),
        1,
        company_ta,
    )

    expected: dict[str, tuple[User, dict[Channel, int]]] = {
        "admin": (company_admin, {never_opened: 3, backstory: 2, own: 3, same_moment: 1}),
        "talent acquisition": (company_ta, {never_opened: 2, backstory: 2, own: 4, same_moment: 2}),
        "hiring manager": (company_hm, {never_opened: 3, backstory: 2}),
        "headhunter": (me, {never_opened: 1, own: 4}),
        "other headhunter": (rival.user, {backstory: 1, same_moment: 1}),
        "ops": (staff_user, {never_opened: 3, backstory: 2, own: 5, same_moment: 3}),
        "pending headhunter": (pending_recruiter_user, {}),
    }
    for role, (user, counts) in expected.items():
        client = client_for(user)
        wanted = {str(channel.pk): count for channel, count in counts.items()}
        paged: dict[str, int] = {}
        following: str | None = f"{CHANNELS}?page_size=2"
        while following:
            body = _page(client, following)
            paged |= {row["id"]: row["unread_count"] for row in body["results"]}
            following = body["next"]
        per_row = {
            str(channel.pk): cast(Any, channel).unread_count
            for channel in with_unread_count(channels_listed_for(user), user)
        }
        whole = {row["id"]: row["unread_count"] for row in client.get(CHANNELS).json()}

        assert paged == wanted, role
        assert per_row == wanted, role
        assert whole == wanted, role
        assert client.get(UNREAD).json() == {"unread": sum(counts.values())}, role


def test_unread_count_needs_a_session(api_client: APIClient) -> None:
    response = api_client.get(UNREAD)

    assert response.status_code == 403
    assert response.json()["code"] == "not_authenticated"


def test_unread_count_does_not_depend_on_the_fan_out(
    client_for,
    company_ta: User,
    recruiter_user: User,
    thread: Channel,
    django_capture_on_commit_callbacks,
) -> None:
    """No worker runs, so no socket event leaves; the count is read from the messages."""
    recruiter_side = client_for(recruiter_user)
    assert recruiter_side.get(UNREAD).json() == {"unread": 0}

    with (
        mock.patch.object(broadcast_message_task, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        posted = client_for(company_ta).post(
            f"{CHANNELS}/{thread.pk}/messages", {"body": "Hello"}, format="multipart"
        )

    assert posted.status_code == 201
    apply_async.assert_called_once()
    assert recruiter_side.get(UNREAD).json() == {"unread": 1}
    recruiter_side.post(f"{CHANNELS}/{thread.pk}/read", {}, format="json")
    assert recruiter_side.get(UNREAD).json() == {"unread": 0}


def test_paged_query_budget(
    client_for,
    company_ta: User,
    company_hm: User,
    staff_user: User,
    company: Company,
    recruiter_profile: RecruiterProfile,
    django_assert_max_num_queries,
) -> None:
    job = JobFactory(company=company, created_by=company_ta, team=company_hm.membership.team)
    clients = {
        "talent acquisition": client_for(company_ta),
        "hiring manager": client_for(company_hm),
        "headhunter": client_for(recruiter_profile.user),
        "ops": client_for(staff_user),
    }
    made = 0
    for threads in (2, 10):
        while made < threads:
            _listed(job, recruiter_profile, _at(made))
            made += 1
        for role, client in clients.items():
            with django_assert_max_num_queries(6):
                body = client.get(f"{CHANNELS}?page_size=30").json()
            assert len(body["results"]) == threads, role
            with django_assert_max_num_queries(5):
                assert client.get(UNREAD).status_code == 200, role
