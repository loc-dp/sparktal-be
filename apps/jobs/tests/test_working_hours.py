"""Working hours (spec 2026-12-06 §3): a fixed type with its start and end time, or Other with a
note. The consistency rules refuse values that disagree; times are required only to submit or
post, and on a save of a job past its draft that sends the working-hours fields."""

from collections.abc import Callable
from datetime import time
from typing import Any, cast

import pytest
from django.core.exceptions import ValidationError as DjangoValidationError
from django.test import Client
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.companies.models import Company
from apps.core.testing.errors import plain_errors
from apps.jobs.lifecycle import missing_for_posting, post_job, submit_job
from apps.jobs.models import ChangeKind, ChangeStatus, Job, JobChangeRequest, JobStatus
from apps.jobs.tests.admin_helpers import job_change_form
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

ClientFor = Callable[[User], APIClient]

BOTH = "Enter both a start and an end time."
LATER = "The end time must be later than the start time."
DESCRIBE = "Describe the working hours."
HOURS = "Enter the working hours (from and to)."
BRIEF = {"role_type": "new_position", "languages": ["en"]}


def _job(company: Company, creator: User, **fields: Any) -> Job:
    values: dict[str, Any] = {
        "company": company,
        "created_by": creator,
        "status": JobStatus.DRAFT,
        "published_at": None,
        "working_hours": "40h_mon_fri",
        **BRIEF,
        **fields,
    }
    return cast(Job, JobFactory(**values))


def _patch(client: APIClient, job: Job, body: dict[str, Any]) -> Any:
    return client.patch(f"/api/v1/jobs/{job.pk}", body, format="json")


# --- Consistency: never requires a value, refuses values that disagree ----------------------


def test_only_start_is_refused(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin)

    response = _patch(client_for(company_admin), job, {"work_start": "08:30"})

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_end": [BOTH]}


def test_end_before_start_is_refused(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin)

    response = _patch(client_for(company_admin), job, {"work_start": "17:30", "work_end": "08:30"})

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_end": [LATER]}


def test_end_equal_start_is_refused(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin)

    response = _patch(client_for(company_admin), job, {"work_start": "08:30", "work_end": "08:30"})

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_end": [LATER]}


def test_other_needs_a_note(client_for: ClientFor, company_admin: User, company: Company) -> None:
    job = _job(company, company_admin)

    response = _patch(
        client_for(company_admin), job, {"working_hours": "other", "working_hours_note": "  "}
    )

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"working_hours_note": [DESCRIBE]}


def test_other_clears_times_on_save(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin, work_start=time(8, 30), work_end=time(17, 30))

    response = _patch(
        client_for(company_admin),
        job,
        {
            "working_hours": "other",
            "working_hours_note": "Ca xoay 06:00 - 14:00 / 14:00 - 22:00",
            "work_start": "08:30",  # left in the hidden inputs
        },
    )

    assert response.status_code == 200, response.json()
    body = response.json()
    assert (body["work_start"], body["work_end"]) == (None, None)
    job.refresh_from_db()
    assert (job.working_hours, job.work_start, job.work_end) == ("other", None, None)
    assert job.working_hours_note == "Ca xoay 06:00 - 14:00 / 14:00 - 22:00"


def test_fixed_type_clears_note_on_save(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin, working_hours="other", working_hours_note="Shifts")

    response = _patch(
        client_for(company_admin),
        job,
        {
            "working_hours": "48h_mon_sat",
            "work_start": "08:00",
            "work_end": "17:00",
            "working_hours_note": "Shifts",  # left in the hidden input
        },
    )

    assert response.status_code == 200, response.json()
    job.refresh_from_db()
    assert job.working_hours_note == ""
    assert (job.work_start, job.work_end) == (time(8, 0), time(17, 0))


def test_blank_type_clears_all_three(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin, work_start=time(8, 30), work_end=time(17, 30))

    response = _patch(client_for(company_admin), job, {"working_hours": ""})

    assert response.status_code == 200, response.json()
    job.refresh_from_db()
    assert (job.working_hours, job.work_start, job.work_end, job.working_hours_note) == (
        "",
        None,
        None,
        "",
    )


def test_model_clean_applies_the_same_rules(company: Company) -> None:
    job = Job(company=company, title="Ops", working_hours="40h_mon_fri", work_start=time(9, 0))
    with pytest.raises(DjangoValidationError) as error:
        job.clean()
    assert error.value.message_dict == {"work_end": [BOTH]}

    job = Job(company=company, title="Ops", working_hours="other", working_hours_note=" ")
    with pytest.raises(DjangoValidationError) as error:
        job.clean()
    assert error.value.message_dict == {"working_hours_note": [DESCRIBE]}

    job = Job(
        company=company,
        title="Ops",
        working_hours="other",
        working_hours_note=" Shifts ",
        work_start=time(9, 0),
        work_end=time(18, 0),
    )
    job.clean()
    assert (job.work_start, job.work_end, job.working_hours_note) == (None, None, "Shifts")


# --- Times required: to submit or post, never for a draft save ------------------------------


def test_draft_save_with_type_and_no_times_is_ok(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin, working_hours="")

    response = _patch(client_for(company_admin), job, {"working_hours": "44h_mon_sat_half"})

    assert response.status_code == 200, response.json()
    assert response.json()["working_hours"] == "44h_mon_sat_half"


def test_submit_needs_times_for_fixed_type(
    client_for: ClientFor, company_ta: User, company: Company
) -> None:
    job = _job(company, company_ta)

    assert missing_for_posting(job) == {"work_start": [HOURS]}
    with pytest.raises(ValidationError) as error:
        submit_job(job, actor=company_ta)
    assert error.value.detail == {"work_start": [HOURS]}

    response = _patch(client_for(company_ta), job, {"intent": "submit"})
    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_start": [HOURS]}
    job.refresh_from_db()
    assert job.status == JobStatus.DRAFT


def test_post_needs_times_for_fixed_type(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin)

    with pytest.raises(ValidationError) as error:
        post_job(job, actor=company_admin)
    assert error.value.detail == {"work_start": [HOURS]}

    response = _patch(client_for(company_admin), job, {"intent": "post"})
    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_start": [HOURS]}

    posted = _patch(
        client_for(company_admin),
        job,
        {"intent": "post", "work_start": "08:30", "work_end": "17:30"},
    )
    assert posted.status_code == 200, posted.json()
    assert posted.json()["status"] == "pending"


def test_other_needs_no_times_to_post(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin, working_hours="other", working_hours_note="Shifts")

    assert missing_for_posting(job) == {}
    response = _patch(client_for(company_admin), job, {"intent": "post"})

    assert response.status_code == 200, response.json()
    assert response.json()["status"] == "pending"


# --- Jobs posted before times existed --------------------------------------------------------


@pytest.fixture
def old_job(company: Company, company_ta: User) -> Job:
    """Live, a fixed type, and no times: every job posted before this change."""
    return _job(company, company_ta, status=JobStatus.ACTIVE, published_at=timezone.now())


def test_edit_without_hours_fields_keeps_old_job_saving(
    client_for: ClientFor, company_admin: User, old_job: Job
) -> None:
    response = _patch(client_for(company_admin), old_job, {"salary_max": "70000000"})

    assert response.status_code == 200, response.json()
    old_job.refresh_from_db()
    assert old_job.salary_max == 70_000_000


def test_edit_that_sends_type_needs_times(
    client_for: ClientFor, company_admin: User, old_job: Job
) -> None:
    response = _patch(client_for(company_admin), old_job, {"working_hours": "44h_mon_sat_half"})

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_start": [HOURS]}
    old_job.refresh_from_db()
    assert old_job.working_hours == "40h_mon_fri"


@pytest.fixture
def staff_client(db: None) -> Client:
    User.objects.create_superuser(
        email="admin@sparktal.vn", password="pass-1234-word", full_name="Sparktal Admin"
    )
    client = Client()
    client.login(email="admin@sparktal.vn", password="pass-1234-word")
    return client


def test_admin_bounty_save_on_old_job(staff_client: Client, old_job: Job) -> None:
    url, data = job_change_form(staff_client, old_job, bounty_pct=22)

    response = staff_client.post(url, data)

    assert response.status_code == 302, response.context["adminform"].form.errors
    old_job.refresh_from_db()
    assert old_job.bounty_pct == 22
    assert (old_job.work_start, old_job.work_end) == (None, None)


# --- Change requests --------------------------------------------------------------------------


def _proposal(job: Job, requester: User, changes: dict[str, Any]) -> JobChangeRequest:
    # Filed straight: `propose_change` already refuses the same payload.
    return JobChangeRequest.objects.create(
        job=job, requested_by=requester, kind=ChangeKind.EDIT, changes=changes
    )


def test_approving_a_proposal_with_type_and_no_times_is_refused(
    client_for: ClientFor, company_admin: User, company_ta: User, old_job: Job
) -> None:
    proposal = _proposal(old_job, company_ta, {"working_hours": "44h_mon_sat_half"})

    response = client_for(company_admin).post(f"/api/v1/change-requests/{proposal.pk}/approve")

    assert response.status_code == 400
    assert plain_errors(response.json()) == {"work_start": [HOURS]}
    proposal.refresh_from_db()
    assert proposal.status == ChangeStatus.PENDING
    old_job.refresh_from_db()
    assert old_job.working_hours == "40h_mon_fri"


def test_approving_a_proposal_with_times_applies_them(
    client_for: ClientFor, company_admin: User, company_ta: User, old_job: Job
) -> None:
    proposal = _proposal(
        old_job,
        company_ta,
        {"working_hours": "44h_mon_sat_half", "work_start": "08:00", "work_end": "17:00"},
    )

    response = client_for(company_admin).post(f"/api/v1/change-requests/{proposal.pk}/approve")

    assert response.status_code == 200, response.json()
    old_job.refresh_from_db()
    assert old_job.working_hours == "44h_mon_sat_half"
    assert (old_job.work_start, old_job.work_end) == (time(8, 0), time(17, 0))


# --- Payloads ----------------------------------------------------------------------------------


def test_times_render_as_hh_mm(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    job = _job(company, company_admin)

    response = _patch(
        client_for(company_admin), job, {"work_start": "08:30:00", "work_end": "17:30"}
    )

    assert response.status_code == 200, response.json()
    body = response.json()
    assert (body["work_start"], body["work_end"], body["working_hours_note"]) == (
        "08:30",
        "17:30",
        "",
    )
    assert client_for(company_admin).get(f"/api/v1/jobs/{job.pk}").json()["work_start"] == "08:30"


def test_public_view_has_the_three_fields(api_client: APIClient, company: Company) -> None:
    job = JobFactory(
        company=company,
        working_hours="40h_mon_fri",
        work_start=time(8, 30),
        work_end=time(17, 30),
    )

    body = api_client.get(f"/api/v1/public/jobs/{job.share_token}").json()

    assert (body["work_start"], body["work_end"], body["working_hours_note"]) == (
        "08:30",
        "17:30",
        "",
    )


def test_headhunter_payload_has_the_three_fields(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, company: Company
) -> None:
    job = JobFactory(
        company=company,
        on_marketplace=False,
        working_hours="other",
        working_hours_note="Ca xoay 3 ca",
    )
    JobAssignmentFactory(job=job, recruiter=recruiter_profile)

    body = recruiter_client.get(f"/api/v1/recruiters/me/jobs/{job.pk}").json()

    assert body["working_hours"] == "other"
    assert (body["work_start"], body["work_end"], body["working_hours_note"]) == (
        None,
        None,
        "Ca xoay 3 ca",
    )
    # A headhunter reads the bounty only as a commission.
    assert not {"bounty_type", "bounty_pct", "bounty_amount"} & body.keys()
