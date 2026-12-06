from collections.abc import Callable
from datetime import datetime, timedelta
from importlib import import_module
from types import SimpleNamespace
from typing import Any, cast

import pytest
from django.apps import apps as django_apps
from django.db import connection
from django.db.migrations.executor import MigrationExecutor
from django.utils import timezone

from apps.accounts.tests.factories import UserFactory
from apps.chat.models import Channel
from apps.companies.models import Company, CompanyMembership, CompanyRole, Team
from apps.companies.tests.factories import CompanyFactory, CompanyMembershipFactory, TeamFactory
from apps.jobs.models import BountyType, Job, JobAssignment, JobComment, JobStatus, JobViewer
from apps.jobs.tests.conftest import Migrator, TeamWorld
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db


def _backfill_distribution() -> None:
    """Run the data migration against the live models, as the companies migration tests do."""
    migration = import_module("apps.jobs.migrations.0009_backfill_distribution")
    migration.backfill(django_apps, SimpleNamespace(connection=connection))


def _bounty(job: Job) -> tuple[str | None, int | None, int | None]:
    job.refresh_from_db()
    amount = job.bounty_amount
    return job.bounty_type, job.bounty_pct, None if amount is None else int(amount)


@pytest.mark.parametrize("status", [JobStatus.DRAFT, JobStatus.SUBMITTED, JobStatus.PENDING])
@pytest.mark.parametrize(
    "bounty",
    [
        {"bounty_type": BountyType.PCT, "bounty_pct": 15},  # the old default
        {"bounty_type": BountyType.FIXED, "bounty_pct": None, "bounty_amount": 90_000_000},
    ],
)
def test_jobs_not_yet_distributed_lose_the_bounty_their_company_chose(
    company: Company, status: str, bounty: dict[str, object]
) -> None:
    # Spec decision 11: Sparktal enters the bounty before it distributes a job.
    job = JobFactory(company=company, status=status, on_marketplace=False, **bounty)

    _backfill_distribution()

    assert _bounty(job) == (None, None, None)


@pytest.mark.parametrize("status", [JobStatus.ACTIVE, JobStatus.CLOSED])
def test_live_and_closed_jobs_keep_their_bounty(company: Company, status: str) -> None:
    pct = JobFactory(
        company=company, status=status, bounty_type=BountyType.PCT, bounty_pct=18, title="Pct"
    )
    fixed = JobFactory(
        company=company,
        status=status,
        bounty_type=BountyType.FIXED,
        bounty_pct=None,
        bounty_amount=90_000_000,
        title="Fixed",
    )

    _backfill_distribution()

    assert _bounty(pct) == ("pct", 18, None)
    assert _bounty(fixed) == ("fixed", None, 90_000_000)


def test_the_history_keeps_the_bounty_it_recorded(company: Company) -> None:
    job = JobFactory(company=company, status=JobStatus.PENDING, bounty_pct=15, on_marketplace=False)
    recorded = [(row.history_id, row.bounty_pct) for row in job.history.all()]

    _backfill_distribution()

    assert _bounty(job) == (None, None, None)
    assert (
        [(row.history_id, row.bounty_pct) for row in job.history.all()]
        == recorded
        == [(recorded[0][0], 15)]
    )


BEFORE_ASSIGN = ("jobs", "0011_job_guarantee_days")
# The chat split (chat 0003) needs the jobs conversions to have run first, so a test that takes
# jobs back past them has to hold chat before the split too, or jobs is moved forward again.
BEFORE_THREADS = "0002_message_application"


def _leaves(executor: MigrationExecutor, **apps: str) -> list[tuple[str, str]]:
    """Every app at its latest migration, except the ones named, which stop where given."""
    return [(app, apps.get(app, name)) for app, name in executor.loader.graph.leaf_nodes()]


@pytest.mark.django_db(transaction=True)
def test_pending_invites_become_assignments() -> None:
    """Spec: a headhunter Sparktal invited and who was still deciding is now on the job.

    The before-state is built by migrating the database back past the conversion, since the
    live app registry no longer has `JobInvite`; it is migrated forward again however the
    test ends.
    """
    # The jobs are made with the live model, before the columns added since are dropped.
    job = JobFactory(on_marketplace=False, team__share=False)
    # An invite nobody could answer any more (the old `open_invites`: a live job only) stays
    # nothing: the job was deleted or closed before the conversion.
    deleted_job = JobFactory(on_marketplace=False, deleted_at=timezone.now(), team__share=False)
    closed_job = JobFactory(on_marketplace=False, status=JobStatus.CLOSED, team__share=False)
    executor = MigrationExecutor(connection)
    before = _leaves(executor, jobs=BEFORE_ASSIGN[1], chat=BEFORE_THREADS)
    executor.migrate(before)
    try:
        executor.loader.build_graph()
        old = executor.loader.project_state(before).apps
        JobInvite = old.get_model("jobs", "JobInvite")
        OldAssignment = old.get_model("jobs", "JobAssignment")

        waiting = RecruiterProfileFactory(nickname="Bluefin")
        unapproved = RecruiterProfileFactory(nickname="Atlas", status=RecruiterStatus.PENDING)
        declined = RecruiterProfileFactory(nickname="Fog Bank")
        came_back = RecruiterProfileFactory(nickname="NorthStar")
        for recruiter, status in (
            (waiting, "pending"),
            (unapproved, "pending"),
            (declined, "declined"),
            (came_back, "pending"),
        ):
            JobInvite.objects.create(job_id=job.pk, recruiter_id=recruiter.pk, status=status)
        # Through the old model, so no channel comes with it: the migration has to make one.
        removed = OldAssignment.objects.create(
            job_id=job.pk, recruiter_id=came_back.pk, left_at=timezone.now()
        )
        for dead in (deleted_job, closed_job):
            JobInvite.objects.create(job_id=dead.pk, recruiter_id=waiting.pk, status="pending")
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())

    held = JobAssignment.objects.filter(job=job, left_at__isnull=True)
    assert sorted(assignment.recruiter.nickname for assignment in held) == ["Bluefin", "NorthStar"]
    assert held.get(recruiter=came_back).pk == removed.pk
    assert not JobAssignment.objects.filter(recruiter__in=[unapproved, declined]).exists()
    channels = Channel.objects.filter(job=job)
    assert sorted(channel.recruiter.nickname for channel in channels) == ["Bluefin", "NorthStar"]
    assert not JobAssignment.objects.filter(job__in=[deleted_job, closed_job]).exists()
    assert not Channel.objects.filter(job__in=[deleted_job, closed_job]).exists()
    assert "jobs_jobinvite" not in connection.introspection.table_names()


BEFORE_COMMENTS = ("jobs", "0012_invites_become_assignments")


def _before_comments[T](build: Callable[[Any], T]) -> T:
    """Run `build(JobQuestion)` with the database just before the conversion, then migrate it
    forward again, however `build` ends.

    The live registry no longer has `JobQuestion`, so `build` gets the historical model.
    """
    executor = MigrationExecutor(connection)
    before = _leaves(executor, jobs=BEFORE_COMMENTS[1], chat=BEFORE_THREADS)
    executor.migrate(before)
    try:
        executor.loader.build_graph()
        return build(executor.loader.project_state(before).apps.get_model("jobs", "JobQuestion"))
    finally:
        executor = MigrationExecutor(connection)
        executor.migrate(executor.loader.graph.leaf_nodes())


def _ask(
    JobQuestion: Any, job: Job, asker: RecruiterProfile, asked: datetime, **fields: Any
) -> Any:
    question = JobQuestion.objects.create(job_id=job.pk, asked_by_id=asker.pk, **fields)
    # `created_at` is `auto_now_add`: set it after the insert.
    JobQuestion.objects.filter(pk=question.pk).update(created_at=asked)
    question.refresh_from_db()
    return question


def _parent_body(reply: JobComment) -> str:
    assert reply.parent is not None
    return reply.parent.body


@pytest.mark.django_db(transaction=True)
def test_questions_become_comments() -> None:
    """Spec §5.3: each question is a headhunter's top-level comment, its answer a reply, both
    at the moments they were written; a hidden question is a hidden comment."""
    job = JobFactory(on_marketplace=False)
    asker = RecruiterProfileFactory(nickname="NorthStar")
    answerer = UserFactory(email="maianh@velapay.vn")
    now = timezone.now()
    hidden = now - timedelta(hours=1)

    def build(JobQuestion: Any) -> dict[str, Any]:
        return {
            "q1": _ask(
                JobQuestion,
                job,
                asker,
                now - timedelta(days=3),
                body="Is the range negotiable?",
                answer="Up to 62M.",
                answered_by_id=answerer.pk,
                answered_at=now - timedelta(days=2),
            ),
            "q2": _ask(
                JobQuestion, job, asker, now - timedelta(days=1), body="Remote from Da Nang?"
            ),
            "q3": _ask(
                JobQuestion,
                job,
                asker,
                now - timedelta(hours=8),
                body="Notice period?",
                answer="45 days.",
                answered_by_id=answerer.pk,
                answered_at=now - timedelta(hours=5),
                hidden_at=hidden,
            ),
        }

    made = _before_comments(build)

    top = JobComment.objects.filter(job=job, parent__isnull=True)
    assert top.count() == 3
    assert all(comment.from_recruiter for comment in top)
    assert all(comment.author_id == asker.user_id for comment in top)
    by_body = {comment.body: comment for comment in top}
    for question in made.values():
        assert by_body[question.body].created_at == question.created_at
    assert by_body["Notice period?"].hidden_at == hidden
    assert by_body["Is the range negotiable?"].hidden_at is None
    assert by_body["Remote from Da Nang?"].hidden_at is None

    replies = JobComment.objects.filter(job=job, parent__isnull=False)
    assert replies.count() == 2
    for reply in replies:
        assert reply.from_recruiter is False
        assert reply.author_id == answerer.pk
        assert reply.hidden_at is None
    assert {(_parent_body(reply), reply.body, reply.created_at) for reply in replies} == {
        ("Is the range negotiable?", "Up to 62M.", made["q1"].answered_at),
        ("Notice period?", "45 days.", made["q3"].answered_at),
    }
    assert "jobs_jobquestion" not in connection.introspection.table_names()


@pytest.mark.django_db(transaction=True)
def test_answer_without_a_time_or_an_answerer_still_becomes_a_reply() -> None:
    """An answer with no `answered_at` is dated like its question, so it never reads as new;
    one whose answerer's account is gone keeps no author but is still the company's."""
    job = JobFactory(on_marketplace=False)
    asker = RecruiterProfileFactory()
    asked = timezone.now() - timedelta(days=5)

    def build(JobQuestion: Any) -> Any:
        _ask(JobQuestion, job, asker, asked, body="Blank answer?", answer="   ")
        return _ask(JobQuestion, job, asker, asked, body="Undated?", answer="Yes.")

    undated = _before_comments(build)

    reply = JobComment.objects.get(job=job, parent__isnull=False)
    assert (_parent_body(reply), reply.body) == (undated.body, "Yes.")
    assert reply.created_at == undated.created_at
    assert (reply.author, reply.from_recruiter) == (None, False)
    assert JobComment.objects.filter(job=job, parent__isnull=True).count() == 2


VIEWERS = "0014_job_viewers"
ONE_TEAM_DROPPED = "0015_drop_job_team"


def _viewer_world(apps: Any) -> SimpleNamespace:
    """Jobs in teams A and B, a team-less one, one in team D (which has no member), members of
    A, B and of a team with no job, and an admin, all written before `JobViewer` and `Job.teams`
    exist.

    The admin has no team: `membership_team_matches_role` forbids an admin's seat a team, so
    the "admin in a team" case cannot be stored. The data step skips admins all the same.
    """
    OldJob = apps.get_model("jobs", "Job")
    company = CompanyFactory(name="Orbit Pay")
    team_a, team_b, team_c, team_d = (TeamFactory(company=company, name=name) for name in "ABCD")

    def member(role: str, team: Team | None) -> CompanyMembership:
        return cast(
            CompanyMembership, CompanyMembershipFactory(company=company, role=role, team=team)
        )

    members = [
        member(CompanyRole.TALENT_ACQUISITION, team_a),
        member(CompanyRole.HIRING_MANAGER, team_a),
        member(CompanyRole.HIRING_MANAGER, team_b),
        member(CompanyRole.TALENT_ACQUISITION, team_c),
    ]
    admin = member(CompanyRole.ADMIN, None)

    def job(team: Team | None, status: str = JobStatus.ACTIVE, **fields: Any) -> Any:
        return OldJob.objects.create(
            company_id=company.pk,
            team_id=team.pk if team else None,
            title=f"Job {OldJob.objects.count()}",
            status=status,
            **fields,
        )

    jobs = [
        job(team_a),
        job(team_a, JobStatus.DRAFT, created_by_id=members[0].user_id),
        job(team_b, JobStatus.PENDING),
        job(None),
        job(team_a, JobStatus.CLOSED, closed_at=timezone.now()),
        job(team_b, deleted_at=timezone.now()),
        job(team_d),
    ]
    return SimpleNamespace(
        members=[member.pk for member in members],
        admin=admin.pk,
        jobs=[job.pk for job in jobs],
        # The one team each job had: `Job.team` is gone once the database is migrated forward.
        team_of={job.pk: job.team_id for job in jobs},
        closed=jobs[4].pk,
        deleted=jobs[5].pk,
        lonely=jobs[6].pk,
        team_d=team_d.pk,
    )


def _check_copied(world: SimpleNamespace, job_ids: list[Any]) -> None:
    """Each job lists the one team it had and exactly the members seated in it."""
    for job in Job.objects.filter(pk__in=job_ids):
        team_id = world.team_of[job.pk]
        assert [team.pk for team in job.teams.all()] == ([team_id] if team_id else [])
        for member in CompanyMembership.objects.filter(pk__in=world.members):
            listed = JobViewer.objects.filter(job=job, membership=member).exists()
            assert listed == (team_id is not None and member.team_id == team_id)


def test_every_teammate_becomes_a_viewer(migrator: Migrator) -> None:
    world = migrator.before(VIEWERS, _viewer_world)

    _check_copied(world, world.jobs)
    assert not JobViewer.objects.filter(membership_id=world.admin).exists()
    # Three jobs of team A (two members each), two of team B (one member), none for team C,
    # one of team D (no member).
    assert JobViewer.objects.filter(job_id__in=world.jobs).count() == 3 * 2 + 2 * 1


def test_a_team_with_no_member_is_copied_without_a_viewer(migrator: Migrator) -> None:
    """The job keeps its team, and nobody but admins and its creator sees it (ruling after
    Task 1: a team of a job may have no viewer)."""
    world = migrator.before(VIEWERS, _viewer_world)

    lonely = Job.objects.get(pk=world.lonely)
    assert [team.pk for team in lonely.teams.all()] == [world.team_d]
    assert not JobViewer.objects.filter(job=lonely).exists()


def test_copy_keeps_closed_and_deleted_jobs(migrator: Migrator) -> None:
    world = migrator.before(VIEWERS, _viewer_world)

    _check_copied(world, [world.closed, world.deleted])
    assert JobViewer.objects.filter(job_id=world.closed).count() == 2
    assert JobViewer.objects.filter(job_id=world.deleted).count() == 1


def _table_names() -> list[str]:
    return connection.introspection.table_names()


def test_reverse_clears_the_new_tables(migrator: Migrator, team_world: TeamWorld) -> None:
    """Migrated back past 0014 (and so past 0015, which gives each job its first team back),
    the new tables are gone and each job is in the one team it had."""
    assert JobViewer.objects.exists()
    w = team_world

    def check(apps: Any) -> None:
        OldJob = apps.get_model("jobs", "Job")
        assert "jobs_jobviewer" not in _table_names()
        assert "jobs_job_teams" not in _table_names()
        assert OldJob.objects.get(pk=w.job_a.pk).team_id == w.team_a.pk
        assert OldJob.objects.get(pk=w.job_b.pk).team_id == w.team_b.pk

    migrator.before(VIEWERS, check)

    # Forward again, 0014 copied the teams back from the column.
    assert [team.pk for team in Job.objects.get(pk=w.job_a.pk).teams.all()] == [w.team_a.pk]
    assert _viewers_of(w.job_a) == {w.ta_publish.pk, w.ta_draft.pk, w.hm_a.pk}


def _viewers_of(job: Job) -> set[Any]:
    return set(JobViewer.objects.filter(job=job).values_list("membership__user", flat=True))


def _job_columns() -> set[str]:
    with connection.cursor() as cursor:
        description = connection.introspection.get_table_description(cursor, "jobs_job")
    return {column.name for column in description}


def test_team_column_is_gone_and_reverse_restores_the_first_team(migrator: Migrator) -> None:
    """Back before 0015, a job's one team is the first of its teams by name; a job with none
    has none."""
    assert "team_id" not in _job_columns()
    company = CompanyFactory()
    alpha, beta, zeta = (
        TeamFactory(company=company, name=name) for name in ("Alpha", "Beta", "Zeta")
    )
    shared = JobFactory(company=company)
    shared.teams.set([zeta, beta, alpha])
    single = JobFactory(company=company)
    single.teams.set([zeta])
    teamless = JobFactory(company=company)

    def restored(apps: Any) -> dict[Any, Any]:
        OldJob = apps.get_model("jobs", "Job")
        return dict(OldJob.objects.values_list("pk", "team_id"))

    team_of = migrator.before(ONE_TEAM_DROPPED, restored)

    assert team_of == {shared.pk: alpha.pk, single.pk: zeta.pk, teamless.pk: None}
    assert "team_id" not in _job_columns()
    # The teams and viewers were never touched on the way.
    assert list(Job.objects.get(pk=shared.pk).teams.order_by("name")) == [alpha, beta, zeta]


@pytest.mark.parametrize("table", ["jobs_job", "jobs_historicaljob"])
def test_working_hours_note_has_a_database_default(table: str) -> None:
    """Code from before 0016 still INSERTs jobs (without the column) during a deploy."""
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT column_default FROM information_schema.columns"
            " WHERE table_name = %s AND column_name = 'working_hours_note'",
            [table],
        )
        (default,) = cursor.fetchone()

    assert default == "''::character varying"
