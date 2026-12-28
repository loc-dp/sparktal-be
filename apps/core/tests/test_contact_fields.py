"""Every phone and email field a client can fill in names its own error, through the real views."""

from collections.abc import Callable
from typing import Any, cast

import pytest
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.tests.factories import CandidateFactory
from apps.companies.models import Company
from apps.recruiters.models import RecruiterProfile

PHONE = {"detail": "Enter a valid phone number.", "code": "phone_invalid"}
EMAIL = {"detail": "Enter a valid email address.", "code": "email_invalid"}
LONG_EMAIL = f"{'a' * 60}@{'b' * 60}.{'c' * 60}.{'d' * 60}.{'e' * 60}.com"

Send = Callable[[dict[str, Any]], Any]


@pytest.fixture
def send(
    request: pytest.FixtureRequest,
    client_for: Callable[[User], APIClient],
    company: Company,
    company_admin: User,
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
) -> Send:
    """Send a body to the endpoint the test names."""
    staff = client_for(cast(User, UserFactory(kind=UserKind.STAFF, is_staff=True)))
    candidate = CandidateFactory(owner=recruiter_profile)
    client, method, path = {
        "candidate create": (recruiter_client, "post", "candidates"),
        "candidate edit": (recruiter_client, "patch", f"candidates/{candidate.pk}"),
        "candidate match": (recruiter_client, "post", "candidates/matches"),
        "own profile": (recruiter_client, "patch", "recruiters/me"),
        "company member": (client_for(company_admin), "post", "company/members"),
        "ops company": (staff, "post", "ops/companies"),
        "ops member": (staff, "post", f"ops/companies/{company.pk}/members"),
        "ops recruiter": (staff, "post", "ops/recruiters"),
    }[request.param]

    def _send(body: dict[str, Any]) -> Any:
        return getattr(client, method)(f"/api/v1/{path}", body, format="json")

    return _send


def first_error(response: Any, name: str) -> dict[str, str]:
    assert response.status_code == 400, response.content
    entry: dict[str, str] = response.json()["fields"][name][0]
    return entry


PHONES = ["candidate create", "candidate edit", "own profile", "ops recruiter"]
EMAILS = [
    ("candidate create", "email"),
    ("candidate edit", "email"),
    ("company member", "email"),
    ("ops company", "admin_email"),
    ("ops member", "email"),
    ("ops recruiter", "email"),
]


@pytest.mark.parametrize("value", ["12345", "not a phone", {}])
@pytest.mark.parametrize("send", PHONES, indirect=True)
def test_a_wrong_phone(send: Send, value: Any) -> None:
    assert first_error(send({"phone": value}), "phone") == PHONE


@pytest.mark.parametrize("value", ["not-an-email", {}])
@pytest.mark.parametrize(("send", "name"), EMAILS, indirect=["send"])
def test_a_wrong_email(send: Send, name: str, value: Any) -> None:
    assert first_error(send({name: value}), name) == EMAIL


@pytest.mark.parametrize(("name", "error"), [("phone", PHONE), ("email", EMAIL)])
@pytest.mark.parametrize("send", ["candidate match"], indirect=True)
def test_a_search_value_that_is_not_text(send: Send, name: str, error: dict[str, str]) -> None:
    assert first_error(send({name: {}}), name) == error


@pytest.mark.parametrize("send", PHONES, indirect=True)
def test_a_blank_or_missing_phone_is_no_error(send: Send) -> None:
    for body in ({"phone": ""}, {}):
        assert "phone" not in send(body).json().get("fields", {})
    assert first_error(send({"phone": None}), "phone")["code"] == "null"


@pytest.mark.parametrize(
    "send", ["candidate create", "candidate edit", "own profile"], indirect=True
)
def test_a_phone_that_is_too_long(send: Send) -> None:
    padded = "+84909172846" + " " * 150 + "x"  # still a number to the phone library

    assert first_error(send({"phone": padded}), "phone")["code"] == "max_length"


@pytest.mark.parametrize(("send", "name"), EMAILS, indirect=["send"])
def test_an_email_that_is_too_long(send: Send, name: str) -> None:
    assert first_error(send({name: LONG_EMAIL}), name)["code"] == "max_length"


@pytest.mark.parametrize(("send", "name"), EMAILS[2:], indirect=["send"])
def test_a_blank_or_missing_email(send: Send, name: str) -> None:
    assert first_error(send({name: ""}), name)["code"] == "blank"
    assert first_error(send({}), name)["code"] == "required"


@pytest.mark.parametrize("send", ["candidate create", "candidate edit"], indirect=True)
def test_a_candidate_needs_no_email(send: Send) -> None:
    for body in ({"email": ""}, {}):
        assert "email" not in send(body).json().get("fields", {})
