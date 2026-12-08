from collections.abc import Callable
from datetime import UTC, date, datetime
from typing import cast

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.home import home_payload
from apps.companies.models import Company
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.jobs.tests.factories import JobCommentFactory, JobFactory
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

HOME = "/api/v1/company/home"


def _application(job: Job, recruiter: RecruiterProfile, stage: str) -> None:
    ApplicationFactory(
        job=job, candidate=CandidateFactory(owner=recruiter), recruiter=recruiter, stage=stage
    )


def test_home_counts_jobs_and_pipeline(
    client_for: Callable[[User], APIClient],
    company: Company,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    active = JobFactory(company=company, title="Senior Backend Engineer")
    JobFactory(company=company, title="Data Analyst", status=JobStatus.PENDING)
    JobFactory(company=company, title="QA Engineer", status=JobStatus.CLOSED)
    _application(active, recruiter_profile, Stage.NEW)
    _application(active, recruiter_profile, Stage.INTERVIEW)

    body = client_for(company_admin).get(HOME).json()

    assert body["jobs"] == {
        "draft": 0,
        "submitted": 0,
        "pending": 1,
        "active": 1,
        "closed": 1,
    }
    assert body["pipeline"]["new"] == 1
    assert body["pipeline"]["interview"] == 1
    assert body["pipeline"]["offer"] == 0


def test_home_lists_active_jobs_with_their_metrics(
    client_for: Callable[[User], APIClient],
    company: Company,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory(company=company, title="Senior Backend Engineer")
    _application(job, recruiter_profile, Stage.NEW)
    JobFactory(company=company, title="Closed Role", status=JobStatus.CLOSED)

    rows = client_for(company_admin).get(HOME).json()["active_jobs"]

    assert [row["title"] for row in rows] == ["Senior Backend Engineer"]
    assert rows[0]["cv_count"] == 1
    assert rows[0]["new_count"] == 1
    assert rows[0]["current_stage"] == "new"
    assert rows[0]["days_open"] >= 0


def test_the_action_center_asks_for_the_decisions_that_are_waiting(
    client_for: Callable[[User], APIClient],
    company: Company,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    waiting = JobFactory(company=company, title="Data Analyst", status=JobStatus.PENDING)
    busy = JobFactory(company=company, title="Senior Backend Engineer")
    _application(busy, recruiter_profile, Stage.NEW)
    _application(busy, recruiter_profile, Stage.NEW)

    actions = client_for(company_admin).get(HOME).json()["actions"]

    assert actions[0] == {
        "kind": "job_pending",
        "title": "Data Analyst",
        "detail": "Waiting for Sparktal",
        "href": f"/jobs/{waiting.pk}",
    }
    assert actions[1] == {
        "kind": "new_applicants",
        "title": "Senior Backend Engineer",
        "detail": "2 new CVs to review",
        "href": f"/jobs/{busy.pk}/applicants",
    }


def test_a_quiet_company_gets_no_actions(
    client_for: Callable[[User], APIClient], company: Company, company_ta: User
) -> None:
    job = JobFactory(company=company, created_by=company_ta, title="Senior Backend Engineer")

    body = client_for(company_ta).get(HOME).json()

    assert [row["id"] for row in body["active_jobs"]] == [str(job.pk)]
    assert body["actions"] == []


def test_a_hiring_manager_only_sees_their_teams_jobs(
    client_for: Callable[[User], APIClient], company: Company, company_hm: User
) -> None:
    JobFactory(company=company, title="Senior Backend Engineer")  # no team: admins only
    JobFactory(company=company, title="Data Analyst", team=company_hm.membership.team)

    body = client_for(company_hm).get(HOME).json()

    assert body["jobs"] == {
        "draft": 0,
        "submitted": 0,
        "pending": 0,
        "active": 1,
        "closed": 0,
    }
    assert [row["title"] for row in body["active_jobs"]] == ["Data Analyst"]


def test_another_company_never_leaks_in(
    client_for: Callable[[User], APIClient], company: Company, other_company_admin: User
) -> None:
    JobFactory(company=company, title="Senior Backend Engineer")

    body = client_for(other_company_admin).get(HOME).json()

    assert body["active_jobs"] == []


def test_a_recruiter_has_no_company_home(
    client_for: Callable[[User], APIClient], recruiter_user: User
) -> None:
    assert client_for(recruiter_user).get(HOME).status_code == 404


def test_signing_out_closes_the_home(api_client: APIClient) -> None:
    assert api_client.get(HOME).status_code == 403


def test_a_submitted_job_waits_for_the_admin_and_the_creator_sees_who(
    client_for: Callable[[User], APIClient], company: Company, company_admin: User, company_ta: User
) -> None:
    job = JobFactory(
        company=company,
        created_by=company_ta,
        title="Platform Engineer",
        status=JobStatus.SUBMITTED,
        published_at=None,
    )

    for_admin = client_for(company_admin).get(HOME).json()
    for_creator = client_for(company_ta).get(HOME).json()

    assert for_admin["actions"][0] == {
        "kind": "job_submitted",
        "title": "Platform Engineer",
        "detail": "Waiting for you to post",
        "href": f"/jobs/{job.pk}/edit",
    }
    assert for_creator["actions"][0] == {
        "kind": "job_submitted",
        "title": "Platform Engineer",
        "detail": "Waiting for your company admin",
        "href": f"/jobs/{job.pk}",
    }
    assert for_admin["jobs"]["submitted"] == for_creator["jobs"]["submitted"] == 1


def test_a_publishing_ta_is_asked_to_post_their_own_submitted_job(
    client_for: Callable[[User], APIClient], company: Company, company_ta: User
) -> None:
    membership = company_ta.membership
    membership.can_publish = True
    membership.save()
    job = JobFactory(
        company=company, created_by=company_ta, status=JobStatus.SUBMITTED, published_at=None
    )

    action = client_for(company_ta).get(HOME).json()["actions"][0]

    assert action["detail"] == "Waiting for you to post"
    assert action["href"] == f"/jobs/{job.pk}/edit"


def test_home_active_jobs_carry_unanswered_questions(
    client_for: Callable[[User], APIClient], company: Company, company_admin: User
) -> None:
    asked = JobFactory(company=company, title="Has questions")
    quiet = JobFactory(company=company, title="Quiet")
    JobCommentFactory(job=asked)
    JobCommentFactory(job=asked)
    answered = JobCommentFactory(job=asked)
    JobCommentFactory(job=asked, parent=answered, author=company_admin)
    JobCommentFactory(job=asked, hidden_at=timezone.now())

    rows = client_for(company_admin).get(HOME).json()["active_jobs"]

    assert {row["id"]: row["unanswered_questions"] for row in rows} == {
        str(asked.pk): 2,
        str(quiet.pk): 0,
    }


def test_home_stage_notes_and_guarantee_focus(
    company: Company, company_admin: User, recruiter_profile: RecruiterProfile
) -> None:
    today = date(2026, 12, 7)
    job = JobFactory(company=company, title="Senior Backend Engineer")
    quiet = JobFactory(company=company, title="Data Analyst")
    partner = RecruiterProfileFactory(nickname="Bluefin Search")
    for member in (recruiter_profile, partner):
        JobAssignment.objects.create(job=job, recruiter=member)
    JobAssignment.objects.create(job=quiet, recruiter=partner)

    def put(recruiter: RecruiterProfile, stage: str, **fields: object) -> Application:
        application = cast(
            Application,
            ApplicationFactory(
                job=job,
                candidate=CandidateFactory(owner=recruiter),
                recruiter=recruiter,
                stage=stage,
            ),
        )
        Application.objects.filter(pk=application.pk).update(**fields)
        application.refresh_from_db()
        return application

    put(recruiter_profile, Stage.SHORTLISTED)
    put(recruiter_profile, Stage.SHORTLISTED)
    put(partner, Stage.SHORTLISTED)
    put(partner, Stage.SCREEN, stage_changed_at=datetime(2026, 12, 2, 3, 0, tzinfo=UTC))
    put(partner, Stage.SCREEN, stage_changed_at=datetime(2026, 12, 5, 3, 0, tzinfo=UTC))
    put(recruiter_profile, Stage.INTERVIEW)
    put(partner, Stage.INTERVIEW)
    put(recruiter_profile, Stage.OFFER, offer_expires_on=date(2026, 12, 20))
    put(recruiter_profile, Stage.OFFER, offer_expires_on=date(2026, 12, 12))
    put(recruiter_profile, Stage.OFFER)
    # Two placements in their guarantee: the one that ends first is the focus; a third passed.
    later = put(partner, Stage.ONBOARDED)
    sooner = put(recruiter_profile, Stage.ONBOARDED)
    passed = put(recruiter_profile, Stage.ONBOARDED)
    PlacementFactory(application=later, start_date=date(2026, 12, 1), guarantee_days=60)
    PlacementFactory(application=sooner, start_date=date(2026, 11, 20), guarantee_days=30)
    PlacementFactory(application=passed, start_date=date(2026, 9, 1), guarantee_days=30)

    body = home_payload(company_admin, today)

    assert body["stage_notes"] == {
        "shortlisted_recruiters": 2,
        "screen_longest_days": 5,
        "interview_unscheduled": 2,
        "offer_nearest_expiry": date(2026, 12, 12),
        "onboarded_in_guarantee": 2,
    }
    assert body["guarantee_focus"] == {
        "candidate_name": sooner.candidate.full_name,
        "job_title": "Senior Backend Engineer",
        "start_date": date(2026, 11, 20),
        "guarantee_days": 30,
        "guarantee_ends_on": date(2026, 12, 20),
        "days_elapsed": 17,
    }
    by_nickname = {row["nickname"]: row for row in body["recruiters"]}
    assert by_nickname["Bluefin Search"] == {
        "id": partner.pk,
        "nickname": "Bluefin Search",
        "job_count": 2,
        "cv_count": 5,
        "interviewing": 1,
        "offers": 0,
    }
    assert by_nickname[recruiter_profile.nickname]["job_count"] == 1
    assert by_nickname[recruiter_profile.nickname]["offers"] == 3
    assert body["recruiters"][0]["nickname"] == recruiter_profile.nickname  # most CVs first
    rows = {row["title"]: row for row in body["active_jobs"]}
    assert rows["Senior Backend Engineer"]["stage_counts"] == {
        "shortlisted": 3,
        "new": 0,
        "screen": 2,
        "interview": 2,
        "offer": 3,
        "onboarded": 3,
        "rejected": 0,
    }
    assert rows["Senior Backend Engineer"]["recruiter_count"] == 2
    assert rows["Senior Backend Engineer"]["needs_you"] is True
    assert rows["Data Analyst"]["stage_counts"]["new"] == 0
    assert rows["Data Analyst"]["recruiter_count"] == 1
    assert rows["Data Analyst"]["needs_you"] is False


def test_home_without_placements_has_no_focus(
    client_for: Callable[[User], APIClient], company: Company, company_admin: User
) -> None:
    body = client_for(company_admin).get(HOME).json()

    assert body["guarantee_focus"] is None
    assert body["recruiters"] == []
    assert body["stage_notes"] == {
        "shortlisted_recruiters": 0,
        "screen_longest_days": None,
        "interview_unscheduled": 0,
        "offer_nearest_expiry": None,
        "onboarded_in_guarantee": 0,
    }


def test_home_active_job_rows_carry_their_guarantee(
    company: Company, company_admin: User, recruiter_profile: RecruiterProfile
) -> None:
    today = date(2026, 12, 7)
    job = JobFactory(company=company, title="With Hire")
    JobFactory(company=company, title="Without")
    later = ApplicationFactory(job=job, stage=Stage.ONBOARDED, recruiter=recruiter_profile)
    sooner = ApplicationFactory(
        job=job, stage=Stage.ONBOARDED, recruiter=recruiter_profile, candidate__full_name="Soon"
    )
    PlacementFactory(application=later, start_date=date(2026, 12, 1), guarantee_days=60)
    PlacementFactory(application=sooner, start_date=date(2026, 11, 20), guarantee_days=30)

    rows = {row["title"]: row for row in home_payload(company_admin, today)["active_jobs"]}

    assert rows["With Hire"]["guarantee"] == {
        "candidate_name": "Soon",
        "days_left": 13,
        "ends_on": date(2026, 12, 20),
    }
    assert rows["Without"]["guarantee"] is None


def test_home_query_count_does_not_grow_with_jobs_or_applications(
    client_for: Callable[[User], APIClient],
    company: Company,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    client = client_for(company_admin)

    def add_job(index: int) -> None:
        job = JobFactory(company=company, title=f"Job {index}")
        JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
        _application(job, recruiter_profile, Stage.NEW)
        _application(job, recruiter_profile, Stage.INTERVIEW)
        _application(job, recruiter_profile, Stage.OFFER)
        hired = ApplicationFactory(
            job=job,
            candidate=CandidateFactory(owner=recruiter_profile),
            recruiter=recruiter_profile,
            stage=Stage.ONBOARDED,
        )
        PlacementFactory(application=hired, start_date=timezone.localdate(), guarantee_days=30)
        JobCommentFactory(job=job, author=recruiter_profile.user)

    def home_queries() -> int:
        client.get(HOME)  # warm the session and caches
        with CaptureQueriesContext(connection) as captured:
            response = client.get(HOME)
        assert response.status_code == 200
        return len(captured)

    add_job(0)
    one_job = home_queries()
    for index in range(1, 5):
        add_job(index)
    five_jobs = home_queries()

    assert len(client.get(HOME).json()["active_jobs"]) == 5
    assert five_jobs == one_job
