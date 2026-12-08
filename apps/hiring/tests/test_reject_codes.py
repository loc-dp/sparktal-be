from typing import Any

import pytest

from apps.hiring.workflow import archive

pytestmark = pytest.mark.django_db


def archive_post(client: Any, application: Any, data: dict[str, Any]) -> Any:
    return client.post(f"/api/v1/applications/{application.pk}/archive", data, format="json")


def test_archive_requires_reason_code(ta_client: Any, application: Any) -> None:
    response = archive_post(ta_client, application, {"reason": "x"})
    assert response.status_code == 400
    assert "reason_code" in response.json()
    application.refresh_from_db()
    assert application.stage == "new"


def test_archive_rejects_an_unknown_code(ta_client: Any, application: Any) -> None:
    response = archive_post(ta_client, application, {"reason_code": "skills"})
    assert response.status_code == 400
    assert "reason_code" in response.json()


def test_archive_other_needs_text(ta_client: Any, application: Any) -> None:
    missing = archive_post(ta_client, application, {"reason_code": "other"})
    assert missing.status_code == 400
    assert missing.json()["reason"] == ["Say why you are archiving this candidate."]
    blank = archive_post(ta_client, application, {"reason_code": "other", "reason": "   "})
    assert blank.status_code == 400
    ok = archive_post(
        ta_client, application, {"reason_code": "other", "reason": "Không phù hợp văn hoá"}
    )
    assert ok.status_code == 200
    assert ok.json()["rejected_reason"] == "Không phù hợp văn hoá"


def test_archive_stores_code_and_text(ta_client: Any, application: Any) -> None:
    response = archive_post(
        ta_client, application, {"reason_code": "salary", "reason": "mong muốn 80 tr"}
    )
    assert response.status_code == 200
    body = response.json()
    assert (body["stage"], body["rejected_reason_code"], body["rejected_reason"]) == (
        "rejected",
        "salary",
        "mong muốn 80 tr",
    )
    application.refresh_from_db()
    assert application.rejected_reason_code == "salary"
    assert application.rejected_reason == "mong muốn 80 tr"


def test_archive_text_is_optional_for_a_listed_code(ta_client: Any, application: Any) -> None:
    body = archive_post(ta_client, application, {"reason_code": "duplicate"}).json()
    assert (body["stage"], body["rejected_reason_code"], body["rejected_reason"]) == (
        "rejected",
        "duplicate",
        "",
    )


def test_archive_command_returns_its_action(application: Any) -> None:
    action = archive(application, "better_fit")
    assert action.application.pk == application.pk
    assert action.application.rejected_reason_code == "better_fit"


def test_recruiter_sees_reason_code(
    client_for: Any, recruiter_user: Any, ta_client: Any, application: Any
) -> None:
    archive_post(ta_client, application, {"reason_code": "salary", "reason": "mong muốn 80 tr"})
    response = client_for(recruiter_user).get(f"/api/v1/recruiters/me/submissions/{application.pk}")
    body = response.json()
    assert body["rejected_reason_code"] == "salary"
    assert body["rejected_reason"] == "mong muốn 80 tr"
