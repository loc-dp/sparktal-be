from typing import Any

import pytest
from django.core import mail
from django.test import Client
from django.urls import reverse

from apps.accounts.invites import InviteError
from apps.accounts.models import User, UserKind
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

PASSWORD_RESET_URL = "/_allauth/browser/v1/auth/password/reset"
LOGIN_URL = "/_allauth/browser/v1/auth/login"


@pytest.fixture
def admin_client(db: None) -> Client:
    User.objects.create_superuser(
        email="admin@sparktal.vn", password="pass-1234-word", full_name="Sparktal Admin"
    )
    client = Client()
    client.login(email="admin@sparktal.vn", password="pass-1234-word")
    return client


def add_url() -> str:
    return reverse("admin:recruiters_recruiterprofile_add")


def form(**overrides: str) -> dict[str, str]:
    return {
        "email": "linh@example.com",
        "full_name": "Linh Pham",
        "nickname": "Linh P",
        "phone": "",
        **overrides,
    }


def counts() -> tuple[int, int]:
    return User.objects.count(), RecruiterProfile.objects.count()


def test_add_page_has_only_the_four_fields(admin_client: Client) -> None:
    response = admin_client.get(add_url())

    assert response.status_code == 200
    names = [name for name in response.context["adminform"].form.fields]
    assert names == ["email", "full_name", "nickname", "phone"]
    fieldset_fields = [
        field
        for _, options in response.context["adminform"].fieldsets
        for field in options["fields"]
    ]
    assert fieldset_fields == ["email", "full_name", "nickname", "phone"]
    assert list(response.context["adminform"].readonly_fields) == []


def test_add_creates_account_and_sends_one_invite(admin_client: Client) -> None:
    response = admin_client.post(add_url(), form(phone="+84901234567"))

    assert response.status_code == 302
    profile = RecruiterProfile.objects.get(nickname="Linh P")
    assert profile.user.email == "linh@example.com"
    assert profile.user.kind == UserKind.RECRUITER
    assert not profile.user.has_usable_password()
    assert profile.status == RecruiterStatus.APPROVED
    assert profile.reviewed_by is not None
    assert profile.reviewed_by.email == "admin@sparktal.vn"
    assert profile.agreed_terms_at is None
    assert str(profile.phone) == "+84901234567"
    assert len(mail.outbox) == 1
    message = mail.outbox[0]
    assert message.to == ["linh@example.com"]
    assert "reset-password?key=" in message.body
    assert "Headhunter" in message.body
    assert "The Sparktal team has invited you" in message.body
    assert "Company" not in message.body


def test_email_taken_leaves_nothing(admin_client: Client) -> None:
    RecruiterProfileFactory(user__email="linh@example.com")
    before = counts()

    response = admin_client.post(add_url(), form(email="Linh@Example.com"))

    assert response.status_code == 200
    assert response.context["adminform"].form.errors["email"]
    assert counts() == before
    assert mail.outbox == []


def test_nickname_taken_shows_on_the_nickname_field(admin_client: Client) -> None:
    RecruiterProfileFactory(nickname="LINH P")
    before = counts()

    response = admin_client.post(add_url(), form())

    assert response.status_code == 200
    assert "nickname" in response.context["adminform"].form.errors
    assert counts() == before
    assert mail.outbox == []


def test_mail_failure_leaves_nothing(admin_client: Client, monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: Any, **kwargs: Any) -> None:
        raise InviteError("The mail server refused the invite.")

    monkeypatch.setattr("apps.recruiters.provisioning.send_password_invite", refuse)
    before = counts()

    response = admin_client.post(add_url(), form())

    assert response.status_code == 200
    errors = response.context["adminform"].form.non_field_errors()
    assert list(errors) == ["The invite email could not be sent. Nothing was created."]
    assert counts() == before
    assert mail.outbox == []


# Rendering the existing change page trips Django's own URLField scheme notice (`linkedin`).
@pytest.mark.filterwarnings("ignore:The default scheme will be changed:DeprecationWarning")
def test_change_page_is_unchanged(admin_client: Client) -> None:
    profile = RecruiterProfileFactory(nickname="Existing One")

    response = admin_client.get(
        reverse("admin:recruiters_recruiterprofile_change", args=[profile.pk])
    )

    assert response.status_code == 200
    names = list(response.context["adminform"].form.fields)
    assert {"user", "nickname", "status", "review_note", "expertise", "bio"} <= set(names)
    assert "email" not in names
    assert {"submitted_at", "reviewed_at", "reviewed_by", "agreed_terms_at"} <= set(
        response.context["adminform"].readonly_fields
    )


def test_invited_recruiter_can_set_a_password_and_reach_their_jobs(admin_client: Client) -> None:
    from rest_framework.test import APIClient

    admin_client.post(add_url(), form())
    body = mail.outbox[0].body
    key = body.split("reset-password?key=")[1].split()[0].strip()

    client = APIClient()
    reset = client.post(
        PASSWORD_RESET_URL, {"key": key, "password": "brand-new-pass-1"}, format="json"
    )
    assert reset.status_code == 401  # the reset is done, the headless client is not signed in
    login = client.post(
        LOGIN_URL, {"email": "linh@example.com", "password": "brand-new-pass-1"}, format="json"
    )
    assert login.status_code == 200

    jobs = client.get("/api/v1/recruiters/me/jobs")

    assert jobs.status_code == 200


def test_an_address_longer_than_the_user_email_column_is_a_form_error(
    admin_client: Client,
) -> None:
    long_address = "a" * 243 + "@example.com"  # 255 characters: one more than `User.email` holds
    assert len(long_address) == 255
    before = counts()

    response = admin_client.post(add_url(), form(email=long_address))

    assert response.status_code == 200
    assert response.context["adminform"].form.errors["email"]
    assert counts() == before
    assert mail.outbox == []
