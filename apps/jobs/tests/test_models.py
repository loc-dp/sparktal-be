from typing import cast

import pytest
from django.db import IntegrityError, transaction

from apps.accounts.models import User
from apps.companies.models import Company, Location
from apps.companies.tests.factories import OfficeFactory
from apps.jobs.models import (
    ChangeKind,
    ChangeStatus,
    Job,
    JobChangeRequest,
    JobComment,
    JobStatus,
    JobViewer,
    PayBasis,
    WorkModel,
)
from apps.jobs.tests.factories import JobCommentFactory, JobFactory

pytestmark = pytest.mark.django_db


def test_defaults_match_the_create_form(company: Company) -> None:
    job = Job.objects.create(company=company, title="Head of Finance", function="finance")

    assert job.status == JobStatus.DRAFT
    assert job.pay_basis == PayBasis.GROSS
    assert job.work_model == WorkModel.ONSITE
    assert (job.bounty_type, job.bounty_pct, job.bounty_amount) == (None, None, None)
    assert len(job.share_token) >= 20
    assert job.published_at is None


def test_share_tokens_are_unique(company: Company) -> None:
    tokens = {JobFactory(company=company).share_token for _ in range(5)}

    assert len(tokens) == 5


def test_history_is_recorded(company: Company) -> None:
    job = JobFactory(company=company, title="Data Analyst")
    job.title = "Senior Data Analyst"
    job.save()

    assert job.history.count() == 2


def test_location_label(company: Company) -> None:
    remote = JobFactory(company=company, work_model=WorkModel.REMOTE, office=None)
    onsite = JobFactory(
        company=company, work_model=WorkModel.ONSITE, office=company.offices.first()
    )

    assert remote.location_label == "Remote (Vietnam)"
    assert onsite.location_label == "Ho Chi Minh City"


def test_a_job_abroad_is_labelled_by_its_office_place(company: Company) -> None:
    office = OfficeFactory(company=company, city=Location.ABROAD, place="Singapore", position=1)
    job = JobFactory(company=company, work_model=WorkModel.HYBRID, office=office)

    assert job.location_label == "Singapore"


def test_new_job_defaults_to_draft(company: Company) -> None:
    job = Job.objects.create(company=company, title="Head of Finance")

    assert job.status == "draft"


def test_draft_may_omit_jd_body(company: Company) -> None:
    job = Job(company=company, title="Head of Finance", function="finance")

    job.full_clean(exclude=["share_token", "created_by"])


def test_one_pending_change_request_per_requester(job: Job, company_ta: User) -> None:
    JobChangeRequest.objects.create(job=job, requested_by=company_ta, kind=ChangeKind.CLOSE)

    with pytest.raises(IntegrityError), transaction.atomic():
        JobChangeRequest.objects.create(job=job, requested_by=company_ta, kind=ChangeKind.EDIT)

    JobChangeRequest.objects.update(status=ChangeStatus.REJECTED)
    JobChangeRequest.objects.create(job=job, requested_by=company_ta, kind=ChangeKind.EDIT)
    assert job.change_requests.filter(status=ChangeStatus.PENDING).count() == 1


@pytest.fixture
def comment(job: Job) -> JobComment:
    return cast(JobComment, JobCommentFactory(job=job))


@pytest.fixture
def comment_with_reply(comment: JobComment, company_ta: User) -> JobComment:
    JobCommentFactory(job=comment.job, parent=comment, author=company_ta)
    return comment


def test_deleting_a_comment_row_deletes_its_replies(comment_with_reply: JobComment) -> None:
    assert JobComment.objects.filter(parent=comment_with_reply).count() == 1

    comment_with_reply.delete()

    assert not JobComment.objects.exists()


def test_deleting_the_author_keeps_the_comment(comment: JobComment) -> None:
    assert comment.from_recruiter is True
    author = comment.author
    assert author is not None

    author.delete()

    comment.refresh_from_db()
    assert comment.author is None
    assert comment.from_recruiter is True


def test_a_member_is_listed_once_per_job(job: Job, company_ta: User) -> None:
    JobViewer.objects.get_or_create(job=job, membership=company_ta.membership)

    with pytest.raises(IntegrityError), transaction.atomic():
        JobViewer.objects.create(job=job, membership=company_ta.membership)


def test_deleting_a_membership_deletes_its_viewer_rows(job: Job, company_ta: User) -> None:
    JobViewer.objects.get_or_create(job=job, membership=company_ta.membership)

    company_ta.membership.delete()

    assert not JobViewer.objects.filter(job=job).exists()
    assert Job.objects.filter(pk=job.pk).exists()
