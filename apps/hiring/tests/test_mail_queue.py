"""Every notification email leaves the request: it is queued, and sent inline only when the
broker is down."""

from collections.abc import Callable
from typing import Any, cast
from unittest import mock

import pytest
from django.core import mail
from django.utils import timezone

from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.hiring.emails import (
    notify_ops_duplicate_review,
    notify_recruiter_outcome,
    notify_recruiter_paid,
)
from apps.hiring.models import Placement, PlacementOutcome
from apps.hiring.tests.factories import PlacementFactory

pytestmark = pytest.mark.django_db


def _placement() -> Placement:
    return cast(
        Placement,
        PlacementFactory(
            application=ApplicationFactory(stage=Stage.ONBOARDED),
            outcome=PlacementOutcome.NO_SHOW,
            paid_amount=25_000_000,
            paid_at=timezone.localdate(),
        ),
    )


def _outcome() -> str:
    placement = _placement()
    notify_recruiter_outcome(placement)
    return str(placement.application.recruiter.user.email)


def _paid() -> str:
    placement = _placement()
    notify_recruiter_paid(placement)
    return str(placement.application.recruiter.user.email)


def _duplicate_review() -> str:
    notify_ops_duplicate_review(cast(Application, ApplicationFactory()))
    return "ops@test.local"


@pytest.mark.parametrize("send", [_outcome, _paid, _duplicate_review])
def test_the_email_is_queued_for_its_one_recipient(send: Callable[[], str]) -> None:
    with mock.patch("apps.core.mail.send_email_task.apply_async") as publish:
        recipient = send()

    assert [call.kwargs["kwargs"]["to"] for call in publish.call_args_list] == [[recipient]]
    assert mail.outbox == []


def test_a_down_broker_sends_the_email_inline() -> None:
    with mock.patch("apps.core.mail.send_email_task.apply_async", side_effect=OSError("down")):
        recipient = _paid()

    sent: list[Any] = mail.outbox
    assert [message.to for message in sent] == [[recipient]]
    assert sent[0].alternatives  # the HTML part is not lost on the way
