"""A headhunter never sees the bounty percentage: they read what they earn (`commission_*`).

Every GET a headhunter's screens call is walked for any key with "bounty" or "pct" in it, the
OpenAPI components those routes reach are checked the same way, and the assigned email is read
for a "%". Sparktal's own portal keeps the bounty fields.
"""

import re
from collections.abc import Iterator
from decimal import Decimal
from typing import Any, cast

import pytest
import yaml
from django.test import override_settings
from drf_spectacular.generators import SchemaGenerator
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import BountyType, Job, JobAssignment
from apps.jobs.notifications import notify_recruiter_assigned
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

LEAK_WORDS = ("bounty", "pct")

RECRUITER_URLS = [
    "/api/v1/recruiters/me/jobs",
    "/api/v1/recruiters/me/jobs/counts",
    "/api/v1/recruiters/me/jobs/{job}",
    "/api/v1/recruiters/me/overview",
    "/api/v1/recruiters/me/vault",
    "/api/v1/recruiters/me/submissions",
    "/api/v1/recruiters/me/submissions/{application}",
    "/api/v1/recruiters/me/placements",
    "/api/v1/chat/channels",
]

MARKETPLACE_URLS = [
    "/api/v1/marketplace/jobs",
    "/api/v1/marketplace/jobs/{job}",
]

# The operations a headhunter's screens call, by path.
RECRUITER_PATH = re.compile(r"^/api/v1/(recruiters/|marketplace/|.*submissions)")


def bounty_keys(node: Any, path: str = "$") -> list[str]:
    """Where in `node` a dict key mentions the bounty or its percentage."""
    found: list[str] = []
    if isinstance(node, dict):
        for key, value in node.items():
            here = f"{path}.{key}"
            if any(word in str(key).lower() for word in LEAK_WORDS):
                found.append(here)
            found += bounty_keys(value, here)
    elif isinstance(node, list):
        for index, value in enumerate(node):
            found += bounty_keys(value, f"{path}[{index}]")
    return found


def commission_keys(node: Any) -> int:
    """How many `commission_estimate` keys `node` holds, so a walk is known to have seen one."""
    if isinstance(node, dict):
        return int("commission_estimate" in node) + sum(map(commission_keys, node.values()))
    if isinstance(node, list):
        return sum(map(commission_keys, node))
    return 0


@pytest.fixture
def seeded(recruiter_profile: RecruiterProfile) -> dict[str, str]:
    """A pct job the headhunter holds with a hire on it, and a second one waiting for a CV."""
    job = cast(Job, JobFactory(title="Payments Lead"))
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)
    waiting = cast(Job, JobFactory(title="Risk Analyst"))
    JobAssignmentFactory(job=waiting, recruiter=recruiter_profile)
    application = cast(
        Application,
        ApplicationFactory(
            job=job,
            candidate=CandidateFactory(owner=recruiter_profile),
            recruiter=recruiter_profile,
            stage=Stage.ONBOARDED,
        ),
    )
    PlacementFactory(application=application)
    return {"job": str(job.pk), "application": str(application.pk)}


@pytest.mark.parametrize("url", [*RECRUITER_URLS, *MARKETPLACE_URLS])
def test_recruiter_payloads_have_no_bounty_field(
    url: str, recruiter_client: APIClient, seeded: dict[str, str]
) -> None:
    with override_settings(MARKETPLACE_ENABLED=True):
        response = recruiter_client.get(url.format(**seeded))

    assert response.status_code == 200, url
    body = response.json()
    assert bounty_keys(body) == [], url
    # The chat channels, the job counts, the submission list and the vault (sums) carry no
    # `commission_estimate`.
    if not any(word in url for word in ("chat", "counts", "vault")) and not url.endswith(
        "/submissions"
    ):
        # The walk saw the commission where the bounty used to be, not an empty page.
        assert commission_keys(body) >= 1, url


def test_the_walk_finds_a_bounty_key() -> None:
    """The control: the walker would catch a leak nested in lists and dicts."""
    leaked = {
        "results": [{"job": {"bounty_label": "18%"}, "fee_pct": 18}],
        "Bounty": 1,
        "commission_estimate": "1",
    }

    assert bounty_keys(leaked) == [
        "$.results[0].job.bounty_label",
        "$.results[0].fee_pct",
        "$.Bounty",
    ]


def _refs(node: Any) -> Iterator[str]:
    """Every component name a `$ref` in `node` points at."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "$ref" and isinstance(value, str):
                yield value.rsplit("/", 1)[-1]
            else:
                yield from _refs(value)
    elif isinstance(node, list):
        for value in node:
            yield from _refs(value)


def test_openapi_recruiter_components_have_no_bounty() -> None:
    schema = yaml.safe_load(yaml.safe_dump(SchemaGenerator().get_schema(request=None, public=True)))
    components = schema["components"]["schemas"]
    operations = [
        operation
        for path, item in schema["paths"].items()
        if RECRUITER_PATH.match(path)
        for operation in item.values()
    ]
    reachable: set[str] = set()
    pending = list(_refs(operations))
    while pending:
        name = pending.pop()
        if name not in reachable:
            reachable.add(name)
            pending += _refs(components[name])

    # The walk reached every payload that used to carry the bounty.
    assert {
        "RecruiterJob",
        "RecruiterJobDetail",
        "WaitingJob",
        "RecruiterOverview",
        "RecruiterPlacement",
        "RecruiterVault",
        "SubmissionDetail",
        "MarketplaceJob",
        "MarketplaceJobListItem",
    } <= reachable
    assert "BountyTypeEnum" not in reachable
    for name in sorted(reachable):
        assert bounty_keys(components[name]) == [], name


def _assigned_email(mailoutbox: list[Any], **job_fields: Any) -> tuple[str, str]:
    job = cast(Job, JobFactory(title="Payments Lead", **job_fields))
    assignment = cast(JobAssignment, JobAssignmentFactory(job=job))
    mailoutbox.clear()
    notify_recruiter_assigned(assignment)
    (message,) = mailoutbox
    return message.body, message.alternatives[0][0]


@pytest.mark.parametrize(
    ("job_fields", "line"),
    [
        (
            {"bounty_pct": 18, "salary_min": 45_000_000, "salary_max": 60_000_000},
            "Commission: ~113.400.000 ₫ (estimate)",
        ),
        (
            {"bounty_pct": 18, "salary_min": None, "salary_max": None},
            "Commission: based on the final salary",
        ),
        (
            {
                "bounty_type": BountyType.FIXED,
                "bounty_pct": None,
                "bounty_amount": Decimal(120_000_000),
            },
            "Commission: 120.000.000 ₫",
        ),
    ],
)
def test_assigned_email_has_no_percent(
    mailoutbox: list[Any], job_fields: dict[str, Any], line: str
) -> None:
    text, html = _assigned_email(mailoutbox, **job_fields)

    assert line in text
    assert line.removeprefix("Commission: ") in html
    assert "%" not in text
    # The layout's own `width="100%"` is the only percent the HTML may hold.
    assert "%" not in html.replace("100%", "")
    assert "bounty" not in text.lower()
    assert "bounty" not in html.lower()


@pytest.fixture
def staff_client(db: None) -> APIClient:
    staff = cast(User, UserFactory(email="ops@sparktal.com", kind=UserKind.STAFF, is_staff=True))
    client = APIClient()
    client.force_login(staff)
    return client


def test_ops_job_detail_still_has_bounty_pct(staff_client: APIClient) -> None:
    job = cast(Job, JobFactory())

    body = staff_client.get(f"/api/v1/ops/jobs/{job.pk}").json()

    assert (body["bounty_type"], body["bounty_pct"], body["bounty_amount"]) == ("pct", 18, None)


def test_ops_placement_still_has_the_bounty_fields(
    staff_client: APIClient, seeded: dict[str, str]
) -> None:
    body = staff_client.get("/api/v1/ops/placements").json()

    (row,) = body["results"]
    assert (row["bounty_type"], row["bounty_pct"], row["bounty_amount"]) == ("pct", 18, None)
    assert "commission_estimate" not in row


def leaking_properties(node: Any, path: str) -> Iterator[str]:
    """Where in a schema `node` a property name mentions the bounty or its percentage."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "properties" and isinstance(value, dict):
                for name, sub_schema in value.items():
                    if any(word in name.lower() for word in LEAK_WORDS):
                        yield f"{path}.{name}"
                    yield from leaking_properties(sub_schema, f"{path}.{name}")
            else:
                yield from leaking_properties(value, path)
    elif isinstance(node, list):
        for value in node:
            yield from leaking_properties(value, path)


def test_no_headhunter_facing_operation_names_the_bounty_or_a_percentage() -> None:
    """Every operation outside Sparktal's own portal: no property and no query parameter says so."""
    schema = yaml.safe_load(yaml.safe_dump(SchemaGenerator().get_schema(request=None, public=True)))
    components = schema["components"]["schemas"]
    operations = {
        f"{method.upper()} {path}": operation
        for path, item in schema["paths"].items()
        if not path.startswith("/api/v1/ops/")
        for method, operation in item.items()
        if isinstance(operation, dict)
    }
    assert "GET /api/v1/recruiters/me/jobs" in operations

    reachable: set[str] = set()
    pending = list(_refs(list(operations.values())))
    while pending:  # a component can point at another one
        name = pending.pop()
        if name not in reachable:
            reachable.add(name)
            pending += _refs(components[name])

    leaks = [
        leak
        for label, operation in operations.items()
        for leak in leaking_properties(operation, label)
    ]
    leaks += [
        leak for name in sorted(reachable) for leak in leaking_properties(components[name], name)
    ]
    leaks += [
        f"{label} ?{parameter['name']}"
        for label, operation in operations.items()
        for parameter in operation.get("parameters", [])
        if parameter.get("in") == "query"
        and any(word in parameter["name"].lower() for word in LEAK_WORDS)
    ]

    assert leaks == []
