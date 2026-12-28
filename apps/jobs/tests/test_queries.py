import pytest
from django.utils import timezone

from apps.candidates.tests.factories import ApplicationFactory
from apps.jobs.models import Job
from apps.jobs.queries import annotate_joined_jobs
from apps.jobs.tests.factories import JobAssignmentFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db


def test_annotate_joined_jobs_puts_held_jobs_first(recruiter_profile: RecruiterProfile) -> None:
    held = JobAssignmentFactory(recruiter=recruiter_profile).job
    left = JobAssignmentFactory(recruiter=recruiter_profile, left_at=timezone.now()).job
    # The newest activity is on the job they left, so only `assigned` can put the other one first.
    ApplicationFactory(job=left, recruiter=recruiter_profile)

    jobs = list(annotate_joined_jobs(Job.objects.all(), recruiter_profile))

    assert jobs == [held, left]
    assert [job.assigned for job in jobs] == [True, False]
