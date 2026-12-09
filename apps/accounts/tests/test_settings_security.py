from datetime import datetime, timedelta
from unittest import mock

import pytest
from allauth.account.forms import default_token_generator as allauth_token_generator
from django.conf import settings
from django.contrib.auth.tokens import PasswordResetTokenGenerator, default_token_generator
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.tests.factories import DEFAULT_TEST_PASSWORD, UserFactory

pytestmark = pytest.mark.django_db

T = datetime(2026, 12, 9, 9, 0, 0)


def _check_at(
    generator: PasswordResetTokenGenerator, user: User, token: str, now: datetime
) -> bool:
    with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=now):
        return generator.check_token(user, token)


def test_only_browser_client() -> None:
    client = APIClient()
    email = "maianh.tran@velapay.vn"
    UserFactory(email=email)
    body = {"email": email, "password": DEFAULT_TEST_PASSWORD}

    assert client.post("/_allauth/app/v1/auth/login", body, format="json").status_code == 404
    assert client.post("/_allauth/browser/v1/auth/login", body, format="json").status_code == 200


def test_reset_token_lifetime() -> None:
    user = UserFactory()
    with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=T):
        token = default_token_generator.make_token(user)

    assert _check_at(default_token_generator, user, token, T + timedelta(days=2, hours=23))
    assert not _check_at(default_token_generator, user, token, T + timedelta(days=3, hours=1))


def test_invite_reset_token_generator_lifetime() -> None:
    # The generator allauth's reset-by-key flow (and so the invite email) actually uses.
    user = UserFactory()
    with mock.patch.object(PasswordResetTokenGenerator, "_now", return_value=T):
        token = allauth_token_generator.make_token(user)

    assert _check_at(allauth_token_generator, user, token, T + timedelta(days=2, hours=23))
    assert not _check_at(allauth_token_generator, user, token, T + timedelta(days=3, hours=1))


def test_reset_timeout_setting_is_three_days() -> None:
    assert settings.PASSWORD_RESET_TIMEOUT == 3 * 24 * 60 * 60
