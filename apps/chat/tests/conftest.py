from typing import cast

import pytest

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.chat.models import Channel
from apps.chat.tests.factories import ChannelFactory
from apps.jobs.models import Job
from apps.recruiters.models import RecruiterProfile


@pytest.fixture
def staff_user(db: None) -> User:
    return cast(User, UserFactory(kind=UserKind.STAFF, is_staff=True, full_name="Hoang Ops"))


@pytest.fixture
def thread(joined_job: Job, recruiter_profile: RecruiterProfile) -> Channel:
    """An empty candidate thread of `joined_job` (created by `company_ta`) with the headhunter."""
    return cast(Channel, ChannelFactory(job=joined_job, recruiter=recruiter_profile))
