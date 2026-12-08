import json
from datetime import UTC, datetime, timedelta
from typing import Any, cast

import pytest
from django.core import mail

from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.hiring.duplicates import duplicate_owner
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

FIRST_SUBMITTED = datetime(2026, 11, 14, 5, 0, tzinfo=UTC)


@pytest.fixture
def first(application: Application) -> Application:
    """The NorthStar Talent submission that owns the candidate."""
    Application.objects.filter(pk=application.pk).update(submitted_at=FIRST_SUBMITTED)
    application.refresh_from_db()
    return application


@pytest.fixture
def duplicate(first: Application) -> Application:
    """The same person, sent again by another agency three days later."""
    other = RecruiterProfileFactory(nickname="Bluefin Search")
    candidate = CandidateFactory(owner=other, full_name=first.candidate.full_name)
    return cast(
        Application,
        ApplicationFactory(
            job=first.job,
            candidate=candidate,
            recruiter=other,
            is_duplicate=True,
            duplicate_of=first,
            submitted_at=FIRST_SUBMITTED + timedelta(days=3),
        ),
    )


def detail(client: Any, application: Application) -> Any:
    return client.get(f"/api/v1/applications/{application.pk}")


def test_duplicate_owner_company_side(ta_client: Any, duplicate: Application) -> None:
    body = detail(ta_client, duplicate).json()
    assert body["duplicate_owner"] == {
        "recruiter_nickname": "NorthStar Talent",
        "owned_until": "2027-11-14",
        "first_submitted_at": "2026-11-14T12:00:00+07:00",
        "stage": "new",
    }


def test_duplicate_owner_is_null_for_a_first_submission(ta_client: Any, first: Application) -> None:
    assert detail(ta_client, first).json()["duplicate_owner"] is None


def test_duplicate_owner_stage_is_null_when_the_first_job_is_invisible(
    team_world: Any, client_for: Any
) -> None:
    world = team_world
    first = world.application_a
    duplicate = ApplicationFactory(
        job=world.job_b,
        candidate__full_name=first.candidate.full_name,
        is_duplicate=True,
        duplicate_of=first,
        submitted_at=first.submitted_at + timedelta(days=3),
    )
    seen_by_b = detail(client_for(world.hm_b), duplicate).json()["duplicate_owner"]
    assert seen_by_b["recruiter_nickname"] == world.recruiter.nickname
    assert seen_by_b["stage"] is None
    seen_by_admin = detail(client_for(world.admin), duplicate).json()["duplicate_owner"]
    assert seen_by_admin["stage"] == "new"


def test_owner_of_a_non_duplicate_is_none(first: Application, company_ta: Any) -> None:
    assert duplicate_owner(first, company_ta) is None


def test_application_list_carries_the_new_fields(
    ta_client: Any, duplicate: Application, first: Application
) -> None:
    rows = ta_client.get(f"/api/v1/jobs/{first.job_id}/applications").json()["results"]
    by_id = {row["id"]: row for row in rows}
    row = by_id[str(duplicate.pk)]
    assert row["duplicate_owner"]["recruiter_nickname"] == "NorthStar Talent"
    assert row["duplicate_owner"]["owned_until"] == "2027-11-14"
    assert row["duplicate_review_requested_at"] is None
    assert row["rejected_reason_code"] is None
    assert row["offer_expires_on"] is None
    assert by_id[str(first.pk)]["duplicate_owner"] is None


def test_recruiter_never_sees_duplicate_owner(
    client_for: Any, duplicate: Application, first: Application
) -> None:
    twin_user = duplicate.recruiter.user
    mine = client_for(twin_user).get(f"/api/v1/recruiters/me/submissions/{duplicate.pk}")
    assert mine.status_code == 200
    body = mine.json()
    assert "duplicate_owner" not in body
    assert "NorthStar Talent" not in json.dumps(body, ensure_ascii=False)
    assert "first_submitted_at" in body


def test_duplicate_review_request(
    ta_client: Any,
    duplicate: Application,
    other_company_admin: Any,
    client_for: Any,
    django_capture_on_commit_callbacks: Any,
) -> None:
    url = f"/api/v1/applications/{duplicate.pk}/duplicate-review"
    mail.outbox.clear()

    with django_capture_on_commit_callbacks(execute=True):
        response = ta_client.post(url)
    assert response.status_code == 200
    body = response.json()
    assert body["duplicate_review_requested_at"] is not None
    duplicate.refresh_from_db()
    assert duplicate.duplicate_review_requested_at is not None
    assert duplicate.duplicate_review_requested_by is not None
    assert [message.to for message in mail.outbox] == [["ops@test.local"]]
    assert duplicate.candidate.full_name in mail.outbox[0].subject
    assert "NorthStar Talent" in mail.outbox[0].body

    with django_capture_on_commit_callbacks(execute=True):
        again = ta_client.post(url)
    assert again.status_code == 409
    assert again.json()["detail"]
    assert len(mail.outbox) == 1

    assert client_for(other_company_admin).post(url).status_code == 404


def test_duplicate_review_needs_a_duplicate(ta_client: Any, first: Application) -> None:
    response = ta_client.post(f"/api/v1/applications/{first.pk}/duplicate-review")
    assert response.status_code == 409
    first.refresh_from_db()
    assert first.duplicate_review_requested_at is None


def test_duplicate_review_only_while_new(ta_client: Any, duplicate: Application) -> None:
    Application.objects.filter(pk=duplicate.pk).update(stage=Stage.SCREEN)
    response = ta_client.post(f"/api/v1/applications/{duplicate.pk}/duplicate-review")
    assert response.status_code == 409


def test_detail_of_an_original_carries_owned_until(ta_client: Any, first: Application) -> None:
    # Submitted 14.11.2026 12:00 local: the agency keeps the candidate for twelve months.
    assert detail(ta_client, first).json()["owned_until"] == "2027-11-14"


def test_owned_until_clamps_to_the_last_day_of_a_shorter_month(
    ta_client: Any, first: Application
) -> None:
    Application.objects.filter(pk=first.pk).update(
        submitted_at=datetime(2027, 2, 28, 5, 0, tzinfo=UTC)
    )
    leap_day_2028 = datetime(2028, 2, 29, 5, 0, tzinfo=UTC)
    assert detail(ta_client, first).json()["owned_until"] == "2028-02-28"
    Application.objects.filter(pk=first.pk).update(submitted_at=leap_day_2028)
    assert detail(ta_client, first).json()["owned_until"] == "2029-02-28"


def test_a_duplicate_has_no_owned_until_of_its_own(ta_client: Any, duplicate: Application) -> None:
    body = detail(ta_client, duplicate).json()
    assert body["owned_until"] is None
    assert body["duplicate_owner"]["owned_until"] == "2027-11-14"


def test_recruiter_detail_never_carries_owned_until(client_for: Any, first: Application) -> None:
    mine = client_for(first.recruiter.user).get(f"/api/v1/recruiters/me/submissions/{first.pk}")
    assert mine.status_code == 200
    assert "owned_until" not in mine.json()
