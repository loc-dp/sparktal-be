"""A leave says why (ruling P17): the reason is required, the note only for "other"."""

from collections.abc import Callable
from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.hiring.models import Placement
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.tests.conftest import TeamWorld

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]


def today() -> date:
    return timezone.localdate()


def in_guarantee(team_world: TeamWorld) -> Placement:
    application = cast(Application, ApplicationFactory(job=team_world.job_a, stage=Stage.ONBOARDED))
    return cast(
        Placement,
        PlacementFactory(
            application=application,
            start_date=today() - timedelta(days=10),
            guarantee_days=60,
        ),
    )


def report(client: APIClient, placement: Placement, **fields: Any) -> Any:
    body = {"outcome": "left", "ended_on": str(today() - timedelta(days=2)), **fields}
    return client.post(f"/api/v1/placements/{placement.pk}/report", body, format="json")


def test_report_left_requires_leave_reason(team_world: TeamWorld, client_for: ClientFor) -> None:
    client = client_for(team_world.admin)
    placement = in_guarantee(team_world)

    missing = report(client, placement, note="Quit")
    unknown = report(client, placement, leave_reason="bored", note="Quit")

    assert missing.status_code == 400
    assert "leave_reason" in missing.json()
    assert unknown.status_code == 400
    assert "leave_reason" in unknown.json()
    placement.refresh_from_db()
    assert placement.outcome == ""


def test_other_reason_needs_a_note_the_rest_do_not(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    client = client_for(team_world.admin)
    other = in_guarantee(team_world)
    resigned = in_guarantee(team_world)

    no_note = report(client, other, leave_reason="other", note="  ")
    ok = report(client, resigned, leave_reason="resigned")

    assert no_note.status_code == 400
    assert "note" in no_note.json()
    assert ok.status_code == 200
    body = ok.json()
    assert (body["status"], body["leave_reason"], body["outcome_note"]) == ("left", "resigned", "")
    resigned.refresh_from_db()
    assert resigned.leave_reason == "resigned"


def test_leave_reason_is_blank_until_a_leave_is_reported(
    team_world: TeamWorld, client_for: ClientFor
) -> None:
    placement = in_guarantee(team_world)

    body = client_for(team_world.admin).get("/api/v1/company/placements").json()

    assert [row["leave_reason"] for row in body["results"] if row["id"] == str(placement.pk)] == [
        ""
    ]


def test_no_show_ignores_a_leave_reason(team_world: TeamWorld, client_for: ClientFor) -> None:
    application = cast(Application, ApplicationFactory(job=team_world.job_a, stage=Stage.ONBOARDED))
    placement = cast(
        Placement,
        PlacementFactory(
            application=application,
            start_date=today() + timedelta(days=3),
            guarantee_days=60,
        ),
    )

    response = client_for(team_world.admin).post(
        f"/api/v1/placements/{placement.pk}/report",
        {"outcome": "no_show", "leave_reason": "resigned"},
        format="json",
    )

    assert response.status_code == 200
    assert response.json()["leave_reason"] == ""


@pytest.mark.parametrize(
    ("reason", "label"),
    [("resigned", "Resigned"), ("let_go", "Let go by the company"), ("other", "Other")],
)
def test_the_recruiter_email_says_why_the_hire_left(
    team_world: TeamWorld,
    mailoutbox: list[Any],
    reason: str,
    label: str,
) -> None:
    """The note is optional now, so the reason itself must reach the recruiter."""
    from apps.hiring.emails import notify_recruiter_outcome

    placement = in_guarantee(team_world)
    placement.outcome = "left"
    placement.ended_on = today()
    placement.leave_reason = reason
    placement.outcome_note = "Moved abroad" if reason == "other" else ""
    placement.save()

    notify_recruiter_outcome(placement)

    message = mailoutbox[-1]
    html = message.alternatives[0][0]
    assert f"Reason: {label}" in message.body
    assert f"Reason: {label}" in html


def test_a_no_show_email_names_no_reason(team_world: TeamWorld, mailoutbox: list[Any]) -> None:
    from apps.hiring.emails import notify_recruiter_outcome

    placement = in_guarantee(team_world)
    placement.outcome = "no_show"
    placement.save()

    notify_recruiter_outcome(placement)

    assert "Reason:" not in mailoutbox[-1].body
