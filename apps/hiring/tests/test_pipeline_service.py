"""`pipeline_payload`: what the board of one job shows (its endpoint: `test_pipeline_endpoint`)."""

import pytest

from apps.accounts.models import User
from apps.candidates.models import Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.hiring.pipeline import pipeline_payload
from apps.hiring.workflow import Action, stage_actions
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db


def test_pipeline_payload_lists_only_this_jobs_applications(
    company_admin: User, joined_job: Job, recruiter_profile: RecruiterProfile
) -> None:
    here = ApplicationFactory(job=joined_job, stage=Stage.SCREEN, recruiter=recruiter_profile)
    elsewhere = JobFactory(company=joined_job.company)
    ApplicationFactory(job=elsewhere, stage=Stage.SCREEN, recruiter=recruiter_profile)

    payload = pipeline_payload(company_admin, joined_job)

    [row] = payload["applications"]
    assert row["id"] == here.pk
    # The candidate page offers both at this stage; the board does not.
    off_the_board = {Action.ARCHIVE, Action.REQUEST_APPROVAL}
    assert off_the_board <= set(stage_actions(Stage.SCREEN, has_rounds=False))
    assert not off_the_board & set(row["actions"])
    [lane] = payload["recruiters"]
    assert (lane["id"], lane["current"]) == (recruiter_profile.pk, True)
