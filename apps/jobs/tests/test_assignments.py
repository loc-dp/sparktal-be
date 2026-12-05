import pytest
from django.db import IntegrityError, transaction
from django.utils import timezone

from apps.chat.models import Channel, Message
from apps.jobs.models import Job, JobAssignment
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db


def test_assignment_opens_no_channel(job: Job, recruiter_profile: RecruiterProfile) -> None:
    assignment = JobAssignment.objects.create(job=job, recruiter=recruiter_profile)

    assert assignment.is_active
    assert not Channel.objects.exists()
    assert not Message.objects.exists()


def test_assignment_is_unique_and_rejoin_opens_no_channel(
    recruiter_profile: RecruiterProfile,
) -> None:
    job = JobFactory()
    assignment = JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
    with pytest.raises(IntegrityError), transaction.atomic():
        JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
    assignment.left_at = timezone.now()
    assignment.save(update_fields=["left_at"])
    assert not assignment.is_active
    assignment.left_at = None
    assignment.save(update_fields=["left_at"])
    assert assignment.is_active
    assert not Channel.objects.filter(job=job).exists()
