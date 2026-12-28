"""Job emails: a failure is logged without anyone's email address, so Sentry and the container
logs never carry one."""

import logging
from typing import Any

import pytest
from django.core.mail import EmailMultiAlternatives

from apps.core.mail import send_safely
from apps.jobs.models import ChangeKind, JobChangeRequest
from apps.jobs.notifications import notify_admins_change_requested, notify_admins_job_submitted
from apps.jobs.tests.conftest import TeamWorld


def _admin_at_example(team_world: TeamWorld) -> None:
    team_world.admin.email = "admin@example.com"
    team_world.admin.save(update_fields=["email"])


def test_send_failure_log_has_no_address(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    message = EmailMultiAlternatives(
        "Job is live", "Body", "from@example.com", ["someone@example.com"]
    )

    def boom(*args: Any, **kwargs: Any) -> int:
        raise OSError("smtp down")

    monkeypatch.setattr(message, "send", boom)

    with caplog.at_level(logging.ERROR):
        send_safely(message)

    assert "Could not send email" in caplog.text
    assert "Job is live" in caplog.text
    assert "to 1 recipient(s)" in caplog.text
    assert "someone@example.com" not in caplog.text


def test_job_submitted_build_failure_log_has_no_admin_address(
    team_world: TeamWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _admin_at_example(team_world)

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("template missing")

    monkeypatch.setattr("apps.jobs.notifications.build_email", boom)

    with caplog.at_level(logging.ERROR):
        notify_admins_job_submitted(team_world.job_a)

    assert f"Could not build the job submitted email for {team_world.admin.pk}" in caplog.text
    assert "admin@example.com" not in caplog.text


def test_change_requested_build_failure_log_has_no_admin_address(
    team_world: TeamWorld, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _admin_at_example(team_world)
    change = JobChangeRequest.objects.create(
        job=team_world.job_a, requested_by=team_world.ta_publish, kind=ChangeKind.CLOSE
    )

    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("template missing")

    monkeypatch.setattr("apps.jobs.notifications.build_email", boom)

    with caplog.at_level(logging.ERROR):
        notify_admins_change_requested(change)

    assert f"Could not build the change requested email for {team_world.admin.pk}" in caplog.text
    assert "admin@example.com" not in caplog.text
