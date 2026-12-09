from unittest.mock import patch

import pytest
from django.core.mail import EmailMessage
from django.test import override_settings

from apps.core.mail import AllowListEmailBackend

ALLOWED = ["long.mai@sparktal.com", "ops@sparktal.com"]


def _message(
    to: list[str], cc: list[str] | None = None, bcc: list[str] | None = None
) -> EmailMessage:
    return EmailMessage("Subject", "Body", "noreply@sparktal.com", to, cc=cc, bcc=bcc)


@pytest.fixture
def sent() -> list[EmailMessage]:
    """What reached the SMTP backend underneath."""
    captured: list[EmailMessage] = []

    def fake_send(self: object, messages: list[EmailMessage]) -> int:
        captured.extend(messages)
        return len(messages)

    with patch("django.core.mail.backends.smtp.EmailBackend.send_messages", fake_send):
        yield captured


@override_settings(EMAIL_ALLOWED_RECIPIENTS=ALLOWED)
def test_mixed_recipients_keep_only_allowed(sent: list[EmailMessage]) -> None:
    message = _message(
        ["Long.Mai@Sparktal.com", "client@acme.vn"], cc=["ops@sparktal.com", "x@y.z"], bcc=["b@c.d"]
    )
    assert AllowListEmailBackend().send_messages([message]) == 1
    assert len(sent) == 1
    assert sent[0].to == ["Long.Mai@Sparktal.com"]
    assert sent[0].cc == ["ops@sparktal.com"]
    assert sent[0].bcc == []


@override_settings(EMAIL_ALLOWED_RECIPIENTS=ALLOWED)
def test_message_with_no_allowed_recipient_is_dropped(sent: list[EmailMessage]) -> None:
    kept = _message(["ops@sparktal.com"])
    dropped = _message(["client@acme.vn"])
    assert AllowListEmailBackend().send_messages([dropped, kept]) == 1
    assert sent == [kept]


@override_settings(EMAIL_ALLOWED_RECIPIENTS=[])
def test_empty_allow_list_sends_nothing(sent: list[EmailMessage]) -> None:
    assert AllowListEmailBackend().send_messages([_message(["ops@sparktal.com"])]) == 0
    assert sent == []


@override_settings(EMAIL_ALLOWED_RECIPIENTS=["OPS@Sparktal.com"])
def test_match_ignores_case(sent: list[EmailMessage]) -> None:
    assert AllowListEmailBackend().send_messages([_message(["ops@sparktal.com"])]) == 1


@override_settings(EMAIL_ALLOWED_RECIPIENTS=ALLOWED)
def test_drop_log_has_no_address(
    sent: list[EmailMessage], caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level("INFO")
    AllowListEmailBackend().send_messages([_message(["client@acme.vn"])])
    assert "client@acme.vn" not in caplog.text
    assert "dropped" in caplog.text
