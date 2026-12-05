from datetime import UTC

import factory
from django.core.files.base import ContentFile
from django.utils import timezone
from factory.django import DjangoModelFactory

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.companies.models import CompanyMembership, CompanyRole, Team
from apps.companies.tests.factories import CompanyFactory, OfficeFactory
from apps.core.testing.pdf import make_pdf
from apps.jobs.models import (
    PRIVATE_STATUSES,
    BountyType,
    JdParse,
    Job,
    JobAssignment,
    JobComment,
    JobStatus,
    JobViewer,
    PayBasis,
    WorkModel,
)
from apps.recruiters.tests.factories import RecruiterProfileFactory


def team_of(user: User | None) -> Team | None:
    membership = getattr(user, "membership", None)
    return membership.team if membership is not None else None


def _share_with_team(job: Job, team: Team) -> None:
    """`team` becomes the job's only team, and every current non-admin member of it a viewer:
    what a job created through the API with the team's people left ticked looks like."""
    job.teams.set([team])
    members = CompanyMembership.objects.filter(team=team).exclude(role=CompanyRole.ADMIN)
    JobViewer.objects.bulk_create(
        [JobViewer(job=job, membership=membership) for membership in members],
        ignore_conflicts=True,
    )


class JobFactory(DjangoModelFactory[Job]):
    """A job in one team, shared with every member of that team, like a job made through the
    API with nobody unticked. `team=` picks the team; left out (or None) it is the creator's,
    and a job with no creator, or an admin's, has none. `team__share=False` writes no team and
    no viewer, for a test that has migrated back before those tables exist."""

    class Meta:
        model = Job
        skip_postgeneration_save = True

    company = factory.SubFactory(CompanyFactory)
    created_by = None
    title = factory.Sequence(lambda n: f"Senior Engineer {n}")
    function = "engineering"
    why_we_need_you = "The payments team needs a fourth backend engineer to keep up with volume."
    roles = "Own the payout service\nReview designs"
    qualifications = "5+ years with Go or Python\nExperience with Postgres"
    salary_min = 45_000_000
    salary_max = 60_000_000
    pay_basis = PayBasis.GROSS
    work_model = WorkModel.HYBRID
    bounty_type = BountyType.PCT
    bounty_pct = 18
    skills = factory.List(["Go", "PostgreSQL"])
    status = JobStatus.ACTIVE
    on_marketplace = True
    published_at = factory.Faker("date_time_this_year", tzinfo=UTC)
    # Posted when it went live, unless it is still with the company.
    posted_at = factory.LazyAttribute(
        lambda job: None if job.status in PRIVATE_STATUSES else job.published_at or timezone.now()
    )
    office = factory.LazyAttribute(
        lambda job: job.company.offices.first() or OfficeFactory(company=job.company)
    )

    @factory.post_generation
    def team(self, create: bool, extracted: Team | None, share: bool = True) -> None:
        team = extracted or team_of(self.created_by)
        if create and share and team is not None:
            _share_with_team(self, team)


def join_job_team(member: User, job: Job) -> None:
    """Move `member` into the job's team (the first by name, if it has several) and list them
    on it, so they see it."""
    membership = member.membership
    membership.team = job.teams.order_by("name").first()
    membership.save(update_fields=["team"])
    add_viewer(job, member)


def add_viewer(job: Job, user: User) -> JobViewer:
    """List company member `user` on `job`; their team becomes one of the job's teams, since a
    viewer always sits in one of them. Never an admin: an admin sees every job by role."""
    membership = user.membership
    assert membership.role != CompanyRole.ADMIN, (
        f"{user.email} is an admin: a JobViewer is never an admin's, admins see every job by role."
    )
    if membership.team_id is not None:
        job.teams.add(membership.team_id)
    viewer, _ = JobViewer.objects.get_or_create(job=job, membership=membership)
    return viewer


def remove_viewer(job: Job, user: User) -> None:
    """Take `user` off `job`'s viewers; the job's teams stay as they are."""
    JobViewer.objects.filter(job=job, membership__user=user).delete()


class JobAssignmentFactory(DjangoModelFactory[JobAssignment]):
    class Meta:
        model = JobAssignment

    job = factory.SubFactory(JobFactory)
    recruiter = factory.SubFactory(RecruiterProfileFactory)


class JdParseFactory(DjangoModelFactory[JdParse]):
    class Meta:
        model = JdParse

    company = factory.SubFactory(CompanyFactory)
    uploaded_by = factory.SubFactory(UserFactory)
    filename = "JD_Senior_Accountant.pdf"
    file = factory.LazyFunction(
        lambda: ContentFile(make_pdf("Senior Accountant\nResponsibilities"), name="jd.pdf")
    )


class JobCommentFactory(DjangoModelFactory[JobComment]):
    """A headhunter's top-level comment unless told otherwise; `from_recruiter` follows the
    author's kind, as `add_comment` sets it."""

    class Meta:
        model = JobComment

    job = factory.SubFactory(JobFactory)
    author = factory.LazyFunction(lambda: RecruiterProfileFactory().user)
    from_recruiter = factory.LazyAttribute(
        lambda comment: comment.author is not None and comment.author.kind == UserKind.RECRUITER
    )
    parent = None
    body = "Is the salary range negotiable for a candidate with 8 years of experience?"
