"""Undo of a stage command: the action log, `action_id` and the 10-minute revert (P2, P3, P11)."""

import uuid
from datetime import date, timedelta
from typing import Any

import pytest
from django.utils import timezone

from apps.candidates.models import Application, Stage
from apps.hiring.models import ApprovalRequest, ApprovalStatus, StageAction, StageActionKind
from apps.hiring.tests.conftest import at_stage
from apps.hiring.workflow import Action, decide_approval, move_forward, request_approval

pytestmark = pytest.mark.django_db

SLOT = {
    "starts_at": "2026-09-22T09:00:00+07:00",
    "ends_at": "2026-09-22T10:00:00+07:00",
    "format": "online",
    "location": "https://meet.google.com/abc-defg-hij",
}


def post(client: Any, application: Any, action: str, data: dict[str, Any] | None = None) -> Any:
    return client.post(f"/api/v1/applications/{application.pk}/{action}", data or {}, format="json")


def revert(client: Any, application: Any, action_id: Any) -> Any:
    return post(client, application, "revert", {"action_id": str(action_id)})


def in_days(days: int) -> date:
    return timezone.localdate() + timedelta(days=days)


def test_move_forward_returns_action_id_and_reverts(ta_client: Any, application: Any) -> None:
    moved = post(ta_client, application, "move-forward").json()
    assert moved["stage"] == "screen"
    assert moved["action_id"] is not None

    response = revert(ta_client, application, moved["action_id"])
    assert response.status_code == 200
    body = response.json()
    assert body["stage"] == "new"
    assert body["action_id"] is None
    assert [entry["stage"] for entry in body["history"]] == ["new", "screen", "new"]
    assert [entry["kind"] for entry in body["history"]] == ["move", "move", "revert"]
    assert body["history"][-1]["kind"] == "revert"
    action = StageAction.objects.get(pk=moved["action_id"])
    assert action.reverted_at is not None
    application.refresh_from_db()
    assert application.stage_changed_at > action.to_stage_changed_at


def test_detail_answers_a_null_action_id(ta_client: Any, application: Any) -> None:
    body = ta_client.get(f"/api/v1/applications/{application.pk}").json()
    assert "action_id" in body
    assert body["action_id"] is None


def test_archive_revert_restores_reason_fields(ta_client: Any, application: Any) -> None:
    archived = post(
        ta_client, application, "archive", {"reason_code": "salary", "reason": "mong muốn 80 tr"}
    ).json()
    assert (archived["stage"], archived["rejected_reason_code"]) == ("rejected", "salary")

    body = revert(ta_client, application, archived["action_id"]).json()
    assert (body["stage"], body["rejected_reason_code"], body["rejected_reason"]) == (
        "new",
        None,
        "",
    )
    application.refresh_from_db()
    assert application.rejected_reason_code is None
    assert application.rejected_reason == ""


def test_archive_as_duplicate_is_revertible(ta_client: Any, application: Any) -> None:
    archived = post(ta_client, application, "archive", {"reason_code": "duplicate"}).json()
    assert revert(ta_client, application, archived["action_id"]).json()["stage"] == "new"


def test_offer_revert_clears_deadline(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.INTERVIEW)
    offered = post(ta_client, application, "offer", {"expires_on": in_days(5).isoformat()}).json()
    assert offered["offer_expires_on"] == in_days(5).isoformat()

    body = revert(ta_client, application, offered["action_id"]).json()
    assert (body["stage"], body["offer_expires_on"]) == ("interview", None)


def test_offer_revert_restores_the_earlier_deadline(ta_client: Any, application: Any) -> None:
    """`offer_expires_on` outlives the Offer stage, so revert writes back what was there."""
    at_stage(application, Stage.INTERVIEW)
    Application.objects.filter(pk=application.pk).update(offer_expires_on=in_days(1))
    offered = post(ta_client, application, "offer", {"expires_on": in_days(9).isoformat()}).json()

    body = revert(ta_client, application, offered["action_id"]).json()
    assert body["offer_expires_on"] == in_days(1).isoformat()


def test_revert_after_window(
    ta_client: Any, application: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    moved = post(ta_client, application, "move-forward").json()
    done_at = StageAction.objects.get(pk=moved["action_id"]).created_at

    monkeypatch.setattr(timezone, "now", lambda: done_at + timedelta(minutes=10, seconds=1))
    late = revert(ta_client, application, moved["action_id"])
    assert late.status_code == 409
    assert "undone" in late.json()["detail"]
    application.refresh_from_db()
    assert application.stage == Stage.SCREEN

    monkeypatch.setattr(timezone, "now", lambda: done_at + timedelta(minutes=10))
    assert revert(ta_client, application, moved["action_id"]).status_code == 200


def test_revert_by_other_user(
    ta_client: Any,
    application: Any,
    company_admin: Any,
    other_company_admin: Any,
    client_for: Any,
) -> None:
    moved = post(ta_client, application, "move-forward").json()

    teammate = revert(client_for(company_admin), application, moved["action_id"])
    assert teammate.status_code == 409
    assert revert(client_for(other_company_admin), application, moved["action_id"]).status_code == (
        404
    )
    application.refresh_from_db()
    assert application.stage == Stage.SCREEN


def test_revert_of_an_action_on_another_application_is_404(
    ta_client: Any, application: Any, joined_job: Any, recruiter_profile: Any
) -> None:
    from apps.candidates.tests.factories import ApplicationFactory

    other = ApplicationFactory(job=joined_job, recruiter=recruiter_profile, stage=Stage.NEW)
    moved = post(ta_client, other, "move-forward").json()

    assert revert(ta_client, application, moved["action_id"]).status_code == 404
    assert revert(ta_client, application, uuid.uuid4()).status_code == 404
    other.refresh_from_db()
    assert other.stage == Stage.SCREEN


def test_revert_needs_an_action_id(ta_client: Any, application: Any) -> None:
    response = post(ta_client, application, "revert", {"action_id": "nope"})
    assert response.status_code == 400
    assert "action_id" in response.json()


def test_revert_conflicts_after_other_save(
    ta_client: Any,
    application: Any,
    company_admin: Any,
    recruiter_client: Any,
    client_for: Any,
) -> None:
    def edit_notes() -> None:
        response = recruiter_client.patch(
            f"/api/v1/recruiters/me/submissions/{application.pk}",
            {"motivation": "Now also wants to mentor juniors."},
            format="json",
        )
        assert response.status_code == 200

    # A save that keeps the stage (another history row) does not block the undo.
    first = post(ta_client, application, "move-forward").json()
    edit_notes()
    assert revert(ta_client, application, first["action_id"]).status_code == 200

    # A teammate's move after the action does.
    second = post(ta_client, application, "move-forward").json()
    edit_notes()
    assert post(client_for(company_admin), application, "interviews", SLOT).status_code == 201
    response = revert(ta_client, application, second["action_id"])
    assert response.status_code == 409
    application.refresh_from_db()
    assert application.stage == Stage.INTERVIEW


def test_revert_conflicts_when_the_stage_moved_outside_the_log(
    ta_client: Any, application: Any
) -> None:
    """The newest action alone is not enough: the stage must still be what it wrote."""
    moved = post(ta_client, application, "move-forward").json()
    Application.objects.filter(pk=application.pk).update(stage_changed_at=timezone.now())
    assert revert(ta_client, application, moved["action_id"]).status_code == 409


def test_revert_twice(ta_client: Any, application: Any) -> None:
    moved = post(ta_client, application, "move-forward").json()
    assert revert(ta_client, application, moved["action_id"]).status_code == 200
    again = revert(ta_client, application, moved["action_id"])
    assert again.status_code == 409
    application.refresh_from_db()
    assert application.stage == Stage.NEW


def test_hire_and_interview_not_revertible(ta_client: Any, application: Any) -> None:
    at_stage(application, Stage.SCREEN)
    interviewed = post(ta_client, application, "interviews", SLOT).json()
    assert interviewed["action_id"] is None
    latest = StageAction.objects.filter(application=application).latest("created_at")
    assert (latest.kind, latest.revertible) == (Action.SET_INTERVIEW, False)
    assert revert(ta_client, application, latest.pk).status_code == 409

    post(ta_client, application, "offer")
    start_date = (timezone.localdate() + timedelta(days=14)).isoformat()
    hired = post(ta_client, application, "hire", {"start_date": start_date}).json()
    assert (hired["stage"], hired["action_id"]) == ("onboarded", None)
    latest = StageAction.objects.filter(application=application).latest("created_at")
    assert (latest.kind, latest.revertible) == (Action.HIRE, False)
    assert revert(ta_client, application, latest.pk).status_code == 409
    application.refresh_from_db()
    assert application.stage == Stage.ONBOARDED


def test_revert_does_not_resurrect_cancelled_approvals(
    ta_client: Any, application: Any, company_ta: Any, company_admin: Any
) -> None:
    approval = request_approval(
        application, requested_by=company_ta, approver=company_admin, note="Skip ahead?"
    )
    moved = post(ta_client, application, "move-forward").json()
    approval.refresh_from_db()
    assert approval.status == ApprovalStatus.CANCELLED

    body = revert(ta_client, application, moved["action_id"]).json()
    assert body["stage"] == "new"
    assert body["pending_approval"] is None
    approval.refresh_from_db()
    assert approval.status == ApprovalStatus.CANCELLED
    assert not ApprovalRequest.objects.filter(status=ApprovalStatus.PENDING).exists()


def test_every_command_logs_who_did_what(
    application: Any, company_ta: Any, company_admin: Any
) -> None:
    approval = request_approval(
        application, requested_by=company_ta, approver=company_admin, note=""
    )
    decide_approval(approval, approve=True, note="Go")
    log = list(StageAction.objects.filter(application=application).order_by("created_at"))
    assert [(a.kind, a.actor, a.from_stage, a.to_stage, a.revertible) for a in log] == [
        (StageActionKind.REQUEST_APPROVAL, company_ta, Stage.NEW, Stage.NEW, False),
        (StageActionKind.DECIDE_APPROVAL, company_admin, Stage.NEW, Stage.SCREEN, False),
    ]
    application.refresh_from_db()
    assert log[-1].to_stage_changed_at == application.stage_changed_at


def test_a_command_without_an_actor_cannot_be_reverted(ta_client: Any, application: Any) -> None:
    action = move_forward(application)
    assert action.actor is None
    assert action.revertible
    assert revert(ta_client, application, action.pk).status_code == 409


def test_action_kinds_are_the_commands_plus_decisions() -> None:
    assert set(StageActionKind.values) == {*Action.values, "decide_approval"}


def test_revert_retracts_the_stage_notification(
    ta_client: Any,
    application: Any,
    monkeypatch: pytest.MonkeyPatch,
    django_capture_on_commit_callbacks: Any,
) -> None:
    retracted: list[str] = []
    monkeypatch.setattr(
        "apps.hiring.actions.retract", lambda *, dedupe_key: retracted.append(dedupe_key)
    )

    moved = post(ta_client, application, "move-forward").json()
    with django_capture_on_commit_callbacks(execute=True):
        assert revert(ta_client, application, moved["action_id"]).status_code == 200
    assert retracted == [f"stage:{moved['action_id']}"]


def test_revert_conflicts_after_an_approval_request_at_the_same_stage(
    ta_client: Any, application: Any, company_ta: Any, company_admin: Any
) -> None:
    """An approval request leaves stage and `stage_changed_at` alone, so only its own log row
    tells the revert that something newer happened; the request must stay pending."""
    moved = move_forward(application, company_ta)
    approval = request_approval(
        moved.application, requested_by=company_ta, approver=company_admin, note="Interview?"
    )

    response = revert(ta_client, application, moved.pk)
    assert response.status_code == 409
    approval.refresh_from_db()
    assert approval.status == ApprovalStatus.PENDING
    application.refresh_from_db()
    assert application.stage == Stage.SCREEN
