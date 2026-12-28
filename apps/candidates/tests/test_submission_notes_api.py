from collections.abc import Callable
from typing import Any

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.core.testing.errors import plain_errors
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

NOTES_LOCKED = "This candidate's notes can no longer be changed."
NOTES_JOB_CLOSED = "This job is closed, so the notes can no longer be changed."

ORIGINAL = {
    "reason_for_leaving": "Limited growth",
    "motivation": "Larger projects",
    "other_notes": "Notice period 30 days",
    "consultant_note": "Strong on Go",
}


@pytest.fixture
def sent(joined_job: Job, recruiter_profile: RecruiterProfile) -> Application:
    application: Application = ApplicationFactory(
        job=joined_job,
        recruiter=recruiter_profile,
        candidate=CandidateFactory(owner=recruiter_profile, client_note="Pool note"),
        **ORIGINAL,
    )
    return application


def url(application: Application) -> str:
    return f"/api/v1/recruiters/me/submissions/{application.pk}"


def company_view(
    client_for: Callable[[User], APIClient], company_ta: User, application: Application
) -> dict[str, Any]:
    body: dict[str, Any] = (
        client_for(company_ta).get(f"/api/v1/applications/{application.pk}").json()
    )
    return body


def test_owner_edits_notes_and_company_reads_the_new_text(
    recruiter_client: APIClient,
    client_for: Callable[[User], APIClient],
    company_ta: User,
    sent: Application,
) -> None:
    response = recruiter_client.patch(
        url(sent),
        {
            "reason_for_leaving": "Wants a bigger team",
            "motivation": "Payments ledger",
            "other_notes": "Available in January",
            "consultant_note": "Great culture fit",
        },
        format="json",
    )

    assert response.status_code == 200, response.content
    assert response.json()["motivation"] == "Payments ledger"
    assert response.json()["consultant_note"] == "Great culture fit"
    seen = company_view(client_for, company_ta, sent)
    assert seen["reason_for_leaving"] == "Wants a bigger team"
    assert seen["motivation"] == "Payments ledger"
    assert seen["other_notes"] == "Available in January"
    assert seen["consultant_note"] == "Great culture fit"


def test_partial_patch_keeps_the_other_notes(
    recruiter_client: APIClient, sent: Application
) -> None:
    response = recruiter_client.patch(url(sent), {"consultant_note": "Changed"}, format="json")

    assert response.status_code == 200
    sent.refresh_from_db()
    assert sent.consultant_note == "Changed"
    assert (sent.reason_for_leaving, sent.motivation, sent.other_notes) == (
        ORIGINAL["reason_for_leaving"],
        ORIGINAL["motivation"],
        ORIGINAL["other_notes"],
    )


def test_optional_notes_can_be_cleared(recruiter_client: APIClient, sent: Application) -> None:
    response = recruiter_client.patch(
        url(sent), {"other_notes": "", "consultant_note": ""}, format="json"
    )

    assert response.status_code == 200
    sent.refresh_from_db()
    assert (sent.other_notes, sent.consultant_note) == ("", "")


@pytest.mark.parametrize("field", ["reason_for_leaving", "motivation"])
def test_blank_reason_is_refused(
    recruiter_client: APIClient, sent: Application, field: str
) -> None:
    response = recruiter_client.patch(url(sent), {field: "   "}, format="json")

    assert response.status_code == 400
    assert [str(message) for message in response.json()[field]] == ["This field may not be blank."]
    sent.refresh_from_db()
    assert getattr(sent, field) == ORIGINAL[field]


def test_notes_locked_after_reject(recruiter_client: APIClient, sent: Application) -> None:
    sent.reject("Not a fit")

    response = recruiter_client.patch(url(sent), {"motivation": "Late edit"}, format="json")

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"detail": NOTES_LOCKED}
    sent.refresh_from_db()
    assert sent.motivation == ORIGINAL["motivation"]


def test_notes_locked_after_onboarded(recruiter_client: APIClient, sent: Application) -> None:
    sent.restore_stage(Stage.ONBOARDED)

    response = recruiter_client.patch(url(sent), {"consultant_note": "Late"}, format="json")

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"detail": NOTES_LOCKED}
    sent.refresh_from_db()
    assert sent.consultant_note == ORIGINAL["consultant_note"]


def test_notes_locked_on_closed_and_deleted_job(
    recruiter_client: APIClient, sent: Application
) -> None:
    job = sent.job
    job.status = JobStatus.CLOSED
    job.save(update_fields=["status"])
    closed = recruiter_client.patch(url(sent), {"motivation": "Edit"}, format="json")
    assert closed.status_code == 400
    assert plain_errors(closed.json()) == {"detail": NOTES_JOB_CLOSED}

    job.status = JobStatus.ACTIVE
    job.deleted_at = timezone.now()
    job.save(update_fields=["status", "deleted_at"])
    deleted = recruiter_client.patch(url(sent), {"motivation": "Edit"}, format="json")
    assert deleted.status_code == 400
    assert plain_errors(deleted.json()) == {"detail": NOTES_JOB_CLOSED}

    sent.refresh_from_db()
    assert sent.motivation == ORIGINAL["motivation"]


def test_removed_recruiter_still_edits(
    recruiter_client: APIClient, sent: Application, recruiter_profile: RecruiterProfile
) -> None:
    JobAssignment.objects.filter(job=sent.job, recruiter=recruiter_profile).update(
        left_at=timezone.now()
    )

    response = recruiter_client.patch(url(sent), {"consultant_note": "Still mine"}, format="json")

    assert response.status_code == 200
    sent.refresh_from_db()
    assert sent.consultant_note == "Still mine"


def test_other_recruiters_submission_is_404(recruiter_client: APIClient, sent: Application) -> None:
    theirs: Application = ApplicationFactory(job=sent.job, **ORIGINAL)

    response = recruiter_client.patch(url(theirs), {"motivation": "Hijack"}, format="json")

    assert response.status_code == 404
    theirs.refresh_from_db()
    assert theirs.motivation == ORIGINAL["motivation"]


def test_edit_is_in_the_history(recruiter_client: APIClient, sent: Application) -> None:
    before = sent.history.count()

    response = recruiter_client.patch(url(sent), {"motivation": "Edited once"}, format="json")

    assert response.status_code == 200
    assert sent.history.count() == before + 1
    assert sent.history.first().motivation == "Edited once"


def test_a_refused_edit_leaves_no_history(recruiter_client: APIClient, sent: Application) -> None:
    sent.reject("Not a fit")
    before = sent.history.count()

    recruiter_client.patch(url(sent), {"motivation": "Late"}, format="json")

    assert sent.history.count() == before


def test_pool_note_edit_does_not_change_sent_cv(
    recruiter_client: APIClient,
    client_for: Callable[[User], APIClient],
    company_ta: User,
    sent: Application,
) -> None:
    before = company_view(client_for, company_ta, sent)

    response = recruiter_client.patch(
        f"/api/v1/candidates/{sent.candidate_id}",
        {"client_note": "Rewritten pool note", "notes": "Rewritten private note"},
        format="json",
    )

    assert response.status_code == 200
    assert response.json()["client_note"] == "Rewritten pool note"
    sent.refresh_from_db()
    assert (
        sent.reason_for_leaving,
        sent.motivation,
        sent.other_notes,
        sent.consultant_note,
    ) == tuple(ORIGINAL.values())
    assert company_view(client_for, company_ta, sent) == before
    detail = recruiter_client.get(url(sent)).json()
    assert detail["consultant_note"] == ORIGINAL["consultant_note"]


def test_only_the_four_notes_can_be_patched(recruiter_client: APIClient, sent: Application) -> None:
    filename = sent.cv_filename

    response = recruiter_client.patch(
        url(sent), {"stage": "offer", "cv_filename": "x.pdf", "motivation": "Fine"}, format="json"
    )

    assert response.status_code == 200
    sent.refresh_from_db()
    assert (sent.stage, sent.cv_filename) == (Stage.NEW, filename)
    assert sent.motivation == "Fine"
