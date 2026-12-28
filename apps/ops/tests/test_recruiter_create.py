"""Sparktal ops: opening a headhunter account (`POST /api/v1/ops/recruiters`)."""

from collections.abc import Callable
from typing import Any

import pytest
from django.core import mail
from rest_framework.test import APIClient

from apps.accounts.invites import InviteError
from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.companies.members import EMAIL_TAKEN
from apps.core.testing.errors import plain_errors
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.provisioning import INVITE_FAILED
from apps.recruiters.serializers import NICKNAME_TAKEN
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]

RECRUITERS = "/api/v1/ops/recruiters"


def create(client: APIClient, **overrides: Any) -> Any:
    body = {"email": "linh@example.com", "full_name": "Linh Pham", "nickname": "Linh P"}
    return client.post(RECRUITERS, {**body, **overrides}, format="json")


def counts() -> tuple[int, int]:
    return User.objects.count(), RecruiterProfile.objects.count()


def test_staff_creates_headhunter_and_invite_is_sent(staff_client: APIClient) -> None:
    response = create(staff_client, phone="+84901234567")

    assert response.status_code == 201
    body = response.json()
    profile = RecruiterProfile.objects.get(nickname="Linh P")
    assert body["id"] == str(profile.pk)
    assert body["email"] == "linh@example.com"
    assert body["full_name"] == "Linh Pham"
    assert body["status"] == "approved"
    assert body["active_jobs"] == 0
    assert profile.status == RecruiterStatus.APPROVED
    assert profile.user.kind == UserKind.RECRUITER
    assert not profile.user.has_usable_password()
    assert str(profile.phone) == "+84901234567"
    assert len(mail.outbox) == 1
    assert mail.outbox[0].to == ["linh@example.com"]
    assert "Headhunter" in mail.outbox[0].body
    assert "The Sparktal team has invited you" in mail.outbox[0].body


def test_the_new_row_has_the_shape_of_the_list_row(staff_client: APIClient) -> None:
    created = create(staff_client).json()

    listed = staff_client.get(RECRUITERS).json()["results"]

    assert listed == [created]


def test_used_email_is_400_and_creates_nothing(staff_client: APIClient) -> None:
    RecruiterProfileFactory(user__email="linh@example.com")
    before = counts()

    response = create(staff_client, email="Linh@Example.com")

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"email": [EMAIL_TAKEN]}
    assert counts() == before
    assert mail.outbox == []


def test_used_nickname_is_400(staff_client: APIClient) -> None:
    RecruiterProfileFactory(nickname="LINH P")
    before = counts()

    response = create(staff_client)

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"nickname": [NICKNAME_TAKEN]}
    assert counts() == before
    assert mail.outbox == []


@pytest.mark.parametrize(
    ("field", "value"),
    [("email", "x" * 250 + "@a.co"), ("full_name", "x" * 121), ("nickname", "x" * 61)],
)
def test_too_long_values_are_400_keyed_by_field(
    staff_client: APIClient, field: str, value: str
) -> None:
    before = counts()

    response = create(staff_client, **{field: value})

    assert response.status_code == 400
    assert list(plain_errors(response.json())) == [field]
    assert counts() == before


def test_a_phone_that_is_not_a_number_is_400(staff_client: APIClient) -> None:
    before = counts()

    response = create(staff_client, phone="not a phone")

    assert response.status_code == 400
    assert list(plain_errors(response.json())) == ["phone"]
    assert counts() == before


def test_mail_failure_is_502_and_creates_nothing(
    staff_client: APIClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise InviteError("The mail server refused the invite.")

    monkeypatch.setattr("apps.recruiters.provisioning.send_password_invite", refuse)
    before = counts()

    response = create(staff_client)

    assert response.status_code == 502
    assert plain_errors(response.json()) == {"detail": INVITE_FAILED}
    assert INVITE_FAILED == "The invite email could not be sent. Nothing was created."
    assert counts() == before
    assert not User.objects.filter(email="linh@example.com").exists()
    assert not RecruiterProfile.objects.filter(nickname="Linh P").exists()


@pytest.mark.parametrize("kind", [UserKind.COMPANY, UserKind.RECRUITER])
def test_non_staff_is_403_like_other_ops_views(client_for: ClientFor, kind: str) -> None:
    user = UserFactory(kind=kind)
    before = counts()

    response = create(client_for(user))

    assert response.status_code == 403
    assert counts() == before


def test_anonymous_cannot_create(db: None) -> None:
    response = create(APIClient())

    assert response.status_code == 403
    assert mail.outbox == []
