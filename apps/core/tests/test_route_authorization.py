"""Walks every API route as an outsider (ARCH-01).

Another company's admin, another recruiter, a recruiter still in review and an anonymous caller
must get a 403 or 404 on every object of the victim tenant, and read nothing of it in what is
theirs or in the refusal. So must a rival recruiter on the same job, but for the job itself. Two
controls keep this from passing for nothing: the victim's own people make the same requests and
get an answer, and the intruders are shown to be working accounts with rows of their own. Ids sent
in request bodies are not probed: the tests of each view own those.
"""

from collections.abc import Iterator
from typing import Any, NamedTuple

import pytest
from django.http.response import HttpResponseBase
from django.urls import URLPattern, URLResolver, get_resolver, reverse
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.core.tests.route_registry import (
    MARK,
    NO_CONTROL,
    OBJECT_ROUTES,
    OTHER_ADMIN,
    OTHER_RECRUITER,
    PENDING_RECRUITER,
    PUBLIC_ROUTES,
    RIVAL,
    SELF_SCOPED_ROUTES,
    TOTALS,
    Owner,
    World,
    build_world,
)
from config.urls import urlpatterns

API_PREFIX = "api/v1/"
REFUSED = (403, 404)


class Route(NamedTuple):
    name: str
    path: str
    methods: tuple[str, ...]


def _walk(patterns: list[URLPattern | URLResolver], prefix: str = "") -> Iterator[Route]:
    for pattern in patterns:
        path = prefix + str(pattern.pattern)
        if isinstance(pattern, URLResolver):
            yield from _walk(pattern.url_patterns, path)
        elif path.startswith(API_PREFIX):
            cls = pattern.callback.view_class
            methods = tuple(
                method
                for method in cls.http_method_names
                if hasattr(cls, method) and method not in ("options", "head")
            )
            yield Route(pattern.name or path, path, methods)


def api_routes() -> list[Route]:
    """Every route under `/api/v1/`, sorted so that all xdist workers collect the same tests."""
    return sorted(_walk(get_resolver().url_patterns))


ROUTES = api_routes()
OBJECT_CALLS = [
    pytest.param(route.name, method, id=f"{route.name}-{method}")
    for route in ROUTES
    if route.name in OBJECT_ROUTES
    for method in route.methods
]
OBJECT_CONTROLS = [
    pytest.param(route.name, "get" if "get" in route.methods else route.methods[0], id=route.name)
    for route in ROUTES
    if route.name in OBJECT_ROUTES and not OBJECT_ROUTES[route.name].no_control
]
SHARED_CALLS = [call for call in OBJECT_CALLS if OBJECT_ROUTES[str(call.values[0])].shared]
SELF_SCOPED_CALLS = [
    pytest.param(route.name, method, id=f"{route.name}-{method}")
    for route in ROUTES
    if route.name in SELF_SCOPED_ROUTES
    for method in route.methods
]
SELF_SCOPED_READS = [
    route.name for route in ROUTES if route.name in SELF_SCOPED_ROUTES and "get" in route.methods
]
OWNERS: tuple[Owner, ...] = ("admin", "recruiter", "staff")
# The filters of `victim_filters` that `chat-unread-count` takes: they leave an outsider nothing.
CHAT_FILTERS = ("job and candidate", "application", "q")
# What each intruder reads of their own -> a text in the answer.
INTRUDERS_OWN = {
    OTHER_ADMIN: {
        "company": "Lumen Retail",
        "company-members": "Lumen Admin",
        "jobs": "Lumen Role",
        "application-review-queue": "Lumen Person",
        "chat-channels": "Lumen message",
    },
    OTHER_RECRUITER: {
        "candidates": "Lumen Person",
        "recruiter-jobs": "Lumen Role",
        "recruiter-submissions": "Lumen Person",
        "chat-channels": "Lumen message",
    },
    RIVAL: {
        "candidates": "Rival Person",
        "recruiter-jobs": f"{MARK} Role",
        "recruiter-submissions": "Rival Person",
    },
    PENDING_RECRUITER: {"me": "Atlas Hunters", "recruiter-me": "Atlas Hunters"},
}


@pytest.fixture
def world(db: None) -> World:
    return build_world()


def signed_in(user: User | None) -> APIClient:
    """A client for `user` (None: signed out). An exception in a view comes back as a 500."""
    client = APIClient()
    client.raise_request_exception = False
    if user is not None:
        client.force_login(user)
    return client


def call(
    client: APIClient, method: str, url: str, data: dict[str, str] | None = None
) -> HttpResponseBase:
    """One request; `data` is the query string of a GET, else the JSON body."""
    if method == "get":
        response: HttpResponseBase = client.get(url, data)
    else:
        response = getattr(client, method)(url, data or {}, format="json")
    return response


def text_of(response: HttpResponseBase) -> str:
    text: str = response.content.decode()
    return text


def victim_filters(world: World) -> dict[str, dict[str, str]]:
    """The query strings an outsider would try, apart, so no filter can hide what another one
    lets through. An endpoint ignores those it does not take."""
    return {
        "no filter": {},
        "job and candidate": {"job": str(world.job.pk), "candidate": str(world.candidate.pk)},
        "application": {
            "application": str(world.application.pk),
            "applications": str(world.application.pk),
        },
        "q": {"q": MARK},
        "search": {"search": MARK},
    }


def leaks_in(response: HttpResponseBase, world: World, actor: str) -> set[object]:
    body = text_of(response)
    return {trace for trace in world.hidden_from(actor) if trace in body}


def totals_in(answer: Any, prefix: str = "") -> dict[str, float]:
    """The numbers above zero in a JSON object and the objects inside it, by dotted key. Lists
    hold rows, not totals."""
    totals: dict[str, float] = {}
    for key, value in answer.items() if isinstance(answer, dict) else ():
        if isinstance(value, dict):
            totals |= totals_in(value, f"{prefix}{key}.")
        elif isinstance(value, int | float) and not isinstance(value, bool) and value:
            totals[f"{prefix}{key}"] = value
    return totals


def test_no_unknown_top_level_routes() -> None:
    assert {str(pattern.pattern) for pattern in urlpatterns} == {"admin/", "_allauth/", API_PREFIX}


def test_every_api_route_is_registered() -> None:
    names = [route.name for route in ROUTES]
    registries = (OBJECT_ROUTES, SELF_SCOPED_ROUTES, PUBLIC_ROUTES)
    registered = [name for registry in registries for name in registry]
    problems = {
        "not registered": set(names) - set(registered),
        "registered but gone": set(registered) - set(names),
        "in two registries": {name for name in registered if registered.count(name) > 1},
        "name used by two routes": {name for name in names if names.count(name) > 1},
        "takes an id, so it is not self-scoped": {
            route.name for route in ROUTES if "<" in route.path
        }
        & set(SELF_SCOPED_ROUTES),
        "not a self-scoped GET": {*TOTALS, *NO_CONTROL} - set(SELF_SCOPED_READS),
        "totals without a control": {
            name for name in TOTALS if not set(OWNERS) & set(TOTALS[name])
        },
    }
    found = [f"{what}: {', '.join(sorted(which))}" for what, which in problems.items() if which]
    assert not found, "Fix apps/core/tests/route_registry.py. " + "; ".join(found)


def test_intruders_are_working_accounts(world: World) -> None:
    """Without this, accounts that can open nothing at all would pass every test below."""
    assert set(INTRUDERS_OWN) == set(world.intruders)
    problems = {}
    for actor, pages in INTRUDERS_OWN.items():
        client = signed_in(world.intruders[actor])
        for name, text in pages.items():
            response = call(client, "get", reverse(name))
            if response.status_code != 200 or text not in text_of(response):
                problems[f"{actor}, {name}"] = response.status_code
    assert problems == {}
    pending = signed_in(world.intruders[PENDING_RECRUITER])
    assert call(pending, "get", reverse("candidates")).status_code == 403


@pytest.mark.parametrize(("name", "method"), OBJECT_CALLS)
def test_intruders_get_403_or_404(name: str, method: str, world: World, settings: Any) -> None:
    probe = OBJECT_ROUTES[name]
    settings.MARKETPLACE_ENABLED = probe.marketplace
    kwargs = probe.kwargs(world)
    url = reverse(name, kwargs=kwargs)
    actors: dict[str, User | None] = {**world.intruders, "anonymous": None}
    if probe.shared:
        del actors[RIVAL]
    problems: dict[str, object] = {}
    for actor, user in actors.items():
        response = call(signed_in(user), method, url)
        if response.status_code not in REFUSED:
            problems[actor] = response.status_code
        elif leaks := leaks_in(response, world, actor) - {str(sent) for sent in kwargs.values()}:
            problems[actor] = leaks
    assert problems == {}


@pytest.mark.parametrize(("name", "method"), SHARED_CALLS)
def test_rival_on_the_job_reads_nothing_of_another_recruiter(
    name: str, method: str, world: World, settings: Any
) -> None:
    probe = OBJECT_ROUTES[name]
    settings.MARKETPLACE_ENABLED = probe.marketplace
    url = reverse(name, kwargs=probe.kwargs(world))
    response = call(signed_in(world.intruders[RIVAL]), method, url)
    assert response.status_code not in (*REFUSED, 500), "not shared: take `shared` off the probe"
    assert leaks_in(response, world, RIVAL) == set()


@pytest.mark.parametrize(("name", "method"), OBJECT_CONTROLS)
def test_owner_reaches_the_object(name: str, method: str, world: World, settings: Any) -> None:
    probe = OBJECT_ROUTES[name]
    settings.MARKETPLACE_ENABLED = probe.marketplace
    url = reverse(name, kwargs=probe.kwargs(world))
    # Any answer about the object will do: a 400 for the empty body, a redirect to a signed link.
    assert call(signed_in(world.owner(probe.owner)), method, url).status_code not in (*REFUSED, 500)


@pytest.mark.parametrize(("name", "method"), SELF_SCOPED_CALLS)
def test_self_scoped_routes_refuse_anonymous(
    name: str, method: str, db: None, settings: Any
) -> None:
    settings.MARKETPLACE_ENABLED = True  # off, its list is a 404 for everyone
    assert call(signed_in(None), method, reverse(name)).status_code == 403


@pytest.mark.parametrize("name", SELF_SCOPED_READS)
def test_self_scoped_routes_show_nothing_of_the_victim(
    name: str, world: World, settings: Any
) -> None:
    settings.MARKETPLACE_ENABLED = True
    problems = {}
    for actor, user in world.intruders.items():
        client = signed_in(user)
        for tried, params in victim_filters(world).items():
            response = call(client, "get", reverse(name), params)
            found = leaks_in(response, world, actor)
            if response.status_code not in (200, *REFUSED):
                found.add(response.status_code)
            if name in TOTALS:
                narrowed = name == "chat-unread-count" and tried in CHAT_FILTERS
                own = {} if narrowed else TOTALS[name].get(actor, {})
                found |= set(totals_in(response.json()).items() ^ own.items())
            if found:
                problems[f"{actor}, {tried}"] = found
    assert problems == {}


@pytest.mark.parametrize("name", [name for name in SELF_SCOPED_READS if name not in NO_CONTROL])
def test_self_scoped_routes_show_the_victim_to_its_own(name: str, world: World) -> None:
    """The control of the test above: with each of its filters, someone who may see the victim's
    rows does, so an outsider's empty answer is the scoping and not the filter."""
    clients = {role: signed_in(world.owner(role)) for role in OWNERS}
    hidden = []
    for tried, params in victim_filters(world).items():
        answers = {
            role: call(client, "get", reverse(name), params) for role, client in clients.items()
        }
        if name in TOTALS:
            seen = all(
                totals_in(answers[role].json()) == TOTALS[name][role]
                for role in OWNERS
                if role in TOTALS[name]
            )
        else:
            seen = any(
                answer.status_code == 200 and leaks_in(answer, world, "anyone")
                for answer in answers.values()
            )
        if not seen:
            hidden.append(tried)
    assert hidden == []


@pytest.mark.parametrize("field", ["email", "phone"])
def test_candidate_matches_stay_in_the_callers_pool(field: str, world: World) -> None:
    """The one read by POST: a contact detail of the victim's candidate finds nobody else's row."""
    details = {field: str(getattr(world.candidate, field))}
    url = reverse("candidate-matches")
    mine = call(signed_in(world.recruiter.user), "post", url, details)
    assert [row["id"] for row in mine.json()] == [str(world.candidate.pk)]
    for actor, user in world.intruders.items():
        response = call(signed_in(user), "post", url, details)
        if actor in (OTHER_RECRUITER, RIVAL):
            assert (response.status_code, response.json()) == (200, []), actor
        else:
            assert response.status_code == 403, actor
            assert leaks_in(response, world, actor) == set(), actor
