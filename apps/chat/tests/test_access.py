from collections.abc import Callable
from typing import Any, cast

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.chat.access import (
    can_access_channel,
    can_post_to_channel,
    channel_audience,
    channels_listed_for,
    channels_visible_to,
    with_unread_count,
)
from apps.chat.models import Channel, ChannelRead, MessageKind
from apps.chat.tests.factories import ChannelFactory, GeneralChannelFactory, MessageFactory
from apps.companies.models import Company, CompanyMembership, CompanyRole
from apps.companies.tests.factories import CompanyMembershipFactory
from apps.jobs.models import Job, JobAssignment, JobStatus
from apps.jobs.tests.conftest import TeamWorld, team_world  # noqa: F401  (team_world: the fixture)
from apps.jobs.tests.factories import JobFactory, add_viewer, remove_viewer
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db


def test_admin_and_ta_see_every_channel_of_their_teams_jobs(
    company: Company, company_admin: User, company_ta: User
) -> None:
    channel = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    assert list(channels_visible_to(company_admin)) == [channel]
    assert list(channels_visible_to(company_ta)) == [channel]


def test_hiring_manager_only_sees_channels_of_their_teams_jobs(
    company: Company, company_hm: User, company_ta: User
) -> None:
    ours = ChannelFactory(job=JobFactory(company=company, team=company_hm.membership.team))
    hidden = ChannelFactory(job=JobFactory(company=company, created_by=company_ta))
    assert list(channels_visible_to(company_hm)) == [ours]
    assert can_access_channel(company_hm, ours)
    assert not can_access_channel(company_hm, hidden)


def test_recruiter_lists_only_own_channels(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    """Two headhunters on one job: each reaches their own candidate threads only."""
    job = JobFactory(company=company)
    rival = RecruiterProfileFactory(nickname="Bluefin Search")
    mine = [_submitted(job, recruiter_profile).channel, _submitted(job, recruiter_profile).channel]
    theirs = [_submitted(job, rival).channel]
    assert set(channels_visible_to(recruiter_user)) == set(mine)
    for channel in mine:
        assert can_access_channel(recruiter_user, channel)
        assert can_post_to_channel(recruiter_user, channel)
    for channel in theirs:
        assert not can_access_channel(recruiter_user, channel)
        assert not can_post_to_channel(recruiter_user, channel)
        assert recruiter_user not in channel_audience(channel)


def test_another_recruiters_channel_on_another_job_is_out_of_reach(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    mine = ChannelFactory(job=JobFactory(company=company), recruiter=recruiter_profile)
    someone_elses = ChannelFactory(job=JobFactory(company=company))
    assert list(channels_visible_to(recruiter_user)) == [mine]
    assert can_access_channel(recruiter_user, mine)
    assert not can_access_channel(recruiter_user, someone_elses)


def test_other_companies_see_nothing(company: Company, other_company_admin: User) -> None:
    channel = ChannelFactory(job=JobFactory(company=company))
    assert list(channels_visible_to(other_company_admin)) == []
    assert not can_access_channel(other_company_admin, channel)
    assert not can_post_to_channel(other_company_admin, channel)


def test_signed_out_reaches_nothing(company: Company) -> None:
    channel = ChannelFactory(job=JobFactory(company=company))
    assert not can_access_channel(None, channel)
    assert not can_post_to_channel(None, channel)
    assert list(channels_visible_to(None)) == []


def test_company_user_sees_team_job_channels_only(team_world: TeamWorld) -> None:  # noqa: F811
    """Candidate threads of a team's job reach that team and the admin, nobody else."""
    world = team_world
    candidate_a = world.application_a.channel
    candidate_b = _submitted(world.job_b, world.recruiter).channel
    assert set(channels_visible_to(world.admin)) == {candidate_a, candidate_b}
    assert set(channels_visible_to(world.hm_a)) == {candidate_a}
    assert set(channels_visible_to(world.hm_b)) == {candidate_b}
    assert can_access_channel(world.hm_a, candidate_a)
    assert can_post_to_channel(world.hm_a, candidate_a)
    assert not can_access_channel(world.hm_b, candidate_a)
    assert not can_post_to_channel(world.hm_b, candidate_a)
    assert world.hm_b not in channel_audience(candidate_a)


def test_audience_is_every_member_who_may_view_the_job_plus_the_recruiter(
    company: Company,
    company_admin: User,
    company_ta: User,
    company_hm: User,
    recruiter_user: User,
    recruiter_profile: RecruiterProfile,
) -> None:
    channel = ChannelFactory(
        job=JobFactory(company=company, created_by=company_ta), recruiter=recruiter_profile
    )
    audience = set(channel_audience(channel))
    assert audience == {company_admin, company_ta, recruiter_user}
    assert company_hm not in audience


def test_unread_counts_messages_from_the_other_side_only(
    company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    channel = ChannelFactory(
        job=JobFactory(company=company, created_by=company_ta), recruiter=recruiter_profile
    )
    MessageFactory(channel=channel, author=recruiter_profile.user)
    MessageFactory(channel=channel, author=recruiter_profile.user)
    MessageFactory(channel=channel, author=company_ta)
    MessageFactory(channel=channel, author=None)
    row = with_unread_count(Channel.objects.all(), company_ta).get(pk=channel.pk)
    assert row.unread_count == 3


def test_unread_is_zero_after_marking_read(
    company: Company, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    channel = ChannelFactory(
        job=JobFactory(company=company, created_by=company_ta), recruiter=recruiter_profile
    )
    MessageFactory(channel=channel, author=recruiter_profile.user)
    channel.refresh_from_db()
    ChannelRead.objects.create(
        channel=channel, user=company_ta, last_read_at=channel.last_message_at
    )
    assert with_unread_count(Channel.objects.all(), company_ta).get(pk=channel.pk).unread_count == 0
    MessageFactory(channel=channel, author=recruiter_profile.user)
    assert with_unread_count(Channel.objects.all(), company_ta).get(pk=channel.pk).unread_count == 1


def test_audience_of_a_candidate_thread(
    company: Company,
    company_admin: User,
    company_ta: User,
    company_hm: User,
    recruiter_profile: RecruiterProfile,
    recruiter_user: User,
) -> None:
    """Job viewers plus the headhunter who submitted the CV; not another headhunter on the job."""
    job = JobFactory(company=company, created_by=company_ta)
    rival = RecruiterProfileFactory(nickname="Bluefin Search")
    _submitted(job, rival)
    thread = _submitted(job, recruiter_profile).channel
    assert set(channel_audience(thread)) == {company_admin, company_ta, recruiter_user}
    assert company_hm not in channel_audience(thread)


def test_closed_job_and_rejected_candidate_still_post(
    company: Company, company_ta: User, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    job = JobFactory(company=company, created_by=company_ta)
    application = _submitted(job, recruiter_profile)
    Application.objects.filter(pk=application.pk).update(stage=Stage.REJECTED)
    Job.objects.filter(pk=job.pk).update(status=JobStatus.CLOSED)
    channel = Channel.objects.select_related("job", "recruiter").get(application=application)
    for user in (company_ta, recruiter_user):
        assert can_post_to_channel(user, channel), user


# --- The general thread of (job, headhunter) is retired: old rows stay, nobody reaches them.


def test_general_channel_is_out_of_reach_for_everyone(
    team_world: TeamWorld,  # noqa: F811
) -> None:
    """The company admin, a member of the job's team and the headhunter who holds the job:
    none of them lists, opens or writes in it."""
    world = team_world
    general = GeneralChannelFactory(job=world.job_a, recruiter=world.recruiter)
    MessageFactory(channel=general, author=world.recruiter.user, body="About the brief")
    candidate = world.application_a.channel
    for user in (world.admin, world.hm_a, world.ta_publish, world.recruiter.user):
        assert general not in channels_visible_to(user), user
        assert candidate in channels_visible_to(user), user
        assert not can_access_channel(user, general), user
        assert not can_post_to_channel(user, general), user


def test_general_channel_has_no_audience(
    company: Company, company_admin: User, company_ta: User, recruiter_profile: RecruiterProfile
) -> None:
    general = GeneralChannelFactory(
        job=JobFactory(company=company, created_by=company_ta), recruiter=recruiter_profile
    )
    assert channel_audience(general) == []


# --- A headhunter's candidate threads are theirs, held job or not.


def _submitted(job: Job, profile: RecruiterProfile) -> Application:
    """The real flow: submitting a CV opens its candidate thread."""
    return cast(
        Application,
        ApplicationFactory(job=job, candidate=CandidateFactory(owner=profile), recruiter=profile),
    )


def _remove(job: Job, profile: RecruiterProfile) -> None:
    JobAssignment.objects.filter(job=job, recruiter=profile).update(left_at=timezone.now())


def test_removed_recruiter_keeps_their_candidate_threads(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    job = JobFactory(company=company)
    JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
    thread = _submitted(job, recruiter_profile).channel
    _remove(job, recruiter_profile)
    thread = Channel.objects.select_related("job", "recruiter__user").get(pk=thread.pk)

    assert list(channels_visible_to(recruiter_user)) == [thread]
    assert can_access_channel(recruiter_user, thread)
    assert can_post_to_channel(recruiter_user, thread)
    assert recruiter_user in channel_audience(thread)


def test_inactive_recruiter_is_left_out_of_the_audience(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    job = JobFactory(company=company)
    thread = _submitted(job, recruiter_profile).channel
    User.objects.filter(pk=recruiter_user.pk).update(is_active=False)
    thread = Channel.objects.select_related("recruiter__user").get(pk=thread.pk)
    assert recruiter_user not in channel_audience(thread)


def test_company_side_is_unchanged_by_a_removal(
    company: Company, company_admin: User, recruiter_profile: RecruiterProfile
) -> None:
    job = JobFactory(company=company)
    JobAssignment.objects.create(job=job, recruiter=recruiter_profile)
    channel = _submitted(job, recruiter_profile).channel
    _remove(job, recruiter_profile)
    assert list(channels_visible_to(company_admin)) == [channel]
    assert can_access_channel(company_admin, channel)
    assert can_post_to_channel(company_admin, channel)
    assert company_admin in channel_audience(channel)


def test_headhunter_channel_filter_is_one_query_however_many_channels(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    for _ in range(3):
        job = JobFactory(company=company)
        GeneralChannelFactory(job=job, recruiter=recruiter_profile)
        _submitted(job, recruiter_profile)
        _submitted(job, recruiter_profile)
    with CaptureQueriesContext(connection) as queries:
        assert len(channels_visible_to(recruiter_user)) == 6
    assert len(queries) == 1


# --- Listed means someone wrote in it: a user message, not a system line.


def test_listed_is_visible_with_at_least_one_user_message(
    company: Company,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
    recruiter_user: User,
) -> None:
    job = JobFactory(company=company)
    quiet = _submitted(job, recruiter_profile).channel  # only the "submitted" line
    talked = _submitted(job, recruiter_profile).channel
    MessageFactory(channel=talked, author=recruiter_user)
    MessageFactory(channel=talked, author=company_admin)  # two user lines: still one row
    MessageFactory(channel=quiet, author=None, kind=MessageKind.SYSTEM, body="Interview summary")

    for user in (company_admin, recruiter_user):
        assert list(channels_visible_to(user).order_by("pk")) == sorted(
            [quiet, talked], key=lambda channel: channel.pk
        )
        assert list(channels_listed_for(user)) == [talked]
    assert list(channels_listed_for(None)) == []


# --- Spec 2026-12-05 §5.3: the audience is who the job lists, not the whole team.


def test_audience_drops_an_unticked_member(team_world: TeamWorld) -> None:  # noqa: F811
    world = team_world
    thread = world.application_a.channel
    assert world.hm_a in channel_audience(thread)

    remove_viewer(world.job_a, world.hm_a)

    audience = channel_audience(thread)
    assert world.hm_a not in audience
    assert set(audience) == {world.admin, world.ta_publish, world.ta_draft, world.recruiter.user}
    assert not can_access_channel(world.hm_a, thread)
    assert thread not in channels_visible_to(world.hm_a)


def test_audience_query_count_is_constant(
    team_world: TeamWorld,  # noqa: F811
    django_assert_max_num_queries: Callable[..., Any],
) -> None:
    world = team_world

    def audience_size() -> int:
        thread = Channel.objects.get(pk=world.application_a.channel.pk)
        with django_assert_max_num_queries(5):  # one of them finds the ops people who joined
            return len(channel_audience(thread))

    few = audience_size()
    for _ in range(6):
        member = cast(
            CompanyMembership,
            CompanyMembershipFactory(
                company=world.company, role=CompanyRole.HIRING_MANAGER, team=world.team_b
            ),
        ).user
        add_viewer(world.job_a, member)
    assert audience_size() == few + 6


# --- Only an approved headhunter reaches chat.


def _owned_thread(company: Company, profile: RecruiterProfile) -> Channel:
    return _submitted(JobFactory(company=company), profile).channel


@pytest.mark.parametrize("status", [RecruiterStatus.REJECTED, RecruiterStatus.PENDING])
def test_unapproved_recruiter_sees_no_channels(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User, status: str
) -> None:
    _owned_thread(company, recruiter_profile)
    RecruiterProfile.objects.filter(pk=recruiter_profile.pk).update(status=status)
    recruiter_user = User.objects.get(pk=recruiter_user.pk)
    assert channels_visible_to(recruiter_user).count() == 0
    assert channels_listed_for(recruiter_user).count() == 0


@pytest.mark.parametrize("status", [RecruiterStatus.REJECTED, RecruiterStatus.PENDING])
def test_unapproved_recruiter_cannot_open_or_post(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User, status: str
) -> None:
    channel = _owned_thread(company, recruiter_profile)
    RecruiterProfile.objects.filter(pk=recruiter_profile.pk).update(status=status)
    recruiter_user = User.objects.get(pk=recruiter_user.pk)
    assert can_access_channel(recruiter_user, channel) is False
    assert can_post_to_channel(recruiter_user, channel) is False


@pytest.mark.parametrize("status", [RecruiterStatus.REJECTED, RecruiterStatus.PENDING])
def test_unapproved_recruiter_not_in_audience(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User, status: str
) -> None:
    channel = _owned_thread(company, recruiter_profile)
    assert recruiter_user in channel_audience(channel)
    RecruiterProfile.objects.filter(pk=recruiter_profile.pk).update(status=status)
    channel = Channel.objects.get(pk=channel.pk)
    assert recruiter_user not in channel_audience(channel)


def test_approved_recruiter_keeps_access(
    company: Company, recruiter_profile: RecruiterProfile, recruiter_user: User
) -> None:
    channel = _owned_thread(company, recruiter_profile)
    assert recruiter_profile.status == RecruiterStatus.APPROVED
    assert channels_visible_to(recruiter_user).count() == 1
    assert can_access_channel(recruiter_user, channel) is True
    assert can_post_to_channel(recruiter_user, channel) is True
    assert recruiter_user in channel_audience(channel)
