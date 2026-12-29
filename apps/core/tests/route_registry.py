"""Every route under `/api/v1/`, sorted by what decides who may reach it, and the victim tenant
that `test_route_authorization` walks them against.

A new endpoint needs one entry here: `OBJECT_ROUTES` when its URL names an object,
`SELF_SCOPED_ROUTES` when it only answers about the caller, `PUBLIC_ROUTES` when anyone may call
it. A self-scoped GET that answers with totals also goes into `TOTALS`, and one that shows nothing
even to the victim into `NO_CONTROL`.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Literal

from django.core.files.base import ContentFile
from django.db.models import Model
from django.utils import timezone

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Application, Candidate, CvParse, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory, CvParseFactory
from apps.chat.models import Channel, Message
from apps.chat.tests.factories import MessageFactory
from apps.companies.models import Company, CompanyMembership, CompanyRole, Office, Team
from apps.companies.tests.factories import (
    CompanyFactory,
    CompanyMembershipFactory,
    OfficeFactory,
    TeamFactory,
)
from apps.core.testing.pdf import make_pdf
from apps.exports.models import CvExport, CvExportStatus
from apps.exports.tests.factories import CvExportFactory
from apps.hiring.models import ApprovalRequest, CandidateNote, Interview, Placement
from apps.hiring.tests.factories import (
    ApprovalRequestFactory,
    CandidateNoteFactory,
    InterviewFactory,
    PlacementFactory,
)
from apps.jobs.models import ChangeKind, JdParse, Job, JobChangeRequest, JobComment, JobStatus
from apps.jobs.tests.factories import (
    JdParseFactory,
    JobAssignmentFactory,
    JobCommentFactory,
    JobFactory,
)
from apps.notifications.models import Notification
from apps.notifications.tests.factories import NotificationFactory
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

# In the name or text of everything the victim owns; no intruder has it anywhere.
MARK = "Zzvictim"

# The intruders. Each works on the platform and has rows of their own, so a scope that lost its
# link to the row ("has any job" for "has this job") lets them in and is noticed.
OTHER_ADMIN = "other company's admin"
OTHER_RECRUITER = "other recruiter"
PENDING_RECRUITER = "pending recruiter"
# On the victim's job like the victim's recruiter, whose candidates and threads stay hidden.
RIVAL = "rival recruiter"

Owner = Literal["admin", "ta", "recruiter", "staff"]


@dataclass(frozen=True)
class World:
    """One company with a row of every kind, its recruiter, Sparktal staff and the intruders."""

    company: Company
    office: Office
    team: Team
    admin: User
    ta: User
    ta_membership: CompanyMembership
    recruiter: RecruiterProfile
    # `job` is live. The others are for what only a job in that state allows; the first two are
    # the `ta`'s own.
    job: Job
    draft_job: Job
    submitted_job: Job
    pending_job: Job
    closed_job: Job
    candidate: Candidate
    application: Application
    channel: Channel
    message: Message
    interview: Interview
    hired_application: Application
    placement: Placement
    approval_request: ApprovalRequest
    note: CandidateNote
    comment: JobComment
    change_request: JobChangeRequest
    cv_export: CvExport
    cv_parse: CvParse
    jd_parse: JdParse
    notification: Notification
    applicant: RecruiterProfile  # waits for Sparktal's review
    staff: User
    intruders: dict[str, User]

    def owner(self, role: Owner) -> User:
        users = {
            "admin": self.admin,
            "ta": self.ta,
            "recruiter": self.recruiter.user,
            "staff": self.staff,
        }
        return users[role]

    def hidden_from(self, actor: str) -> set[str]:
        """What no answer to `actor`, an intruder or an anonymous caller, may contain: the mark
        and the id of every row above that is not Sparktal's or an intruder's. The rival reads
        the job, so for them it is what belongs to the victim's recruiter or company alone."""
        rows = {name: row for name, row in vars(self).items() if name not in ("staff", "intruders")}
        assert all(isinstance(row, Model) for row in rows.values())
        texts = {MARK}
        if actor == RIVAL:
            for shared in ("company", "office", "job", "comment"):
                del rows[shared]
            texts = {
                self.candidate.full_name,
                self.hired_application.candidate.full_name,
                self.recruiter.nickname,
                self.recruiter.user.full_name,
                self.message.body,
                self.note.body,
            }
        return texts | {str(row.pk) for row in rows.values()} | {str(self.recruiter.user_id)}


def _intruders(victim_job: Job) -> dict[str, User]:
    """The other admin and the other recruiter share one job, one CV on it and its thread; the
    rival has a CV of their own on `victim_job`."""
    other_admin: User = CompanyMembershipFactory(
        company__name="Lumen Retail", role=CompanyRole.ADMIN, user__full_name="Lumen Admin"
    ).user
    other_recruiter: RecruiterProfile = RecruiterProfileFactory(nickname="Northstar")
    their_job = JobFactory(
        company=other_admin.membership.company,
        created_by=other_admin,
        title="Lumen Role",
        on_marketplace=False,
    )
    JobAssignmentFactory(job=their_job, recruiter=other_recruiter)
    submitted = ApplicationFactory(
        job=their_job, candidate__owner=other_recruiter, candidate__full_name="Lumen Person"
    )
    MessageFactory(channel=submitted.channel, author=other_recruiter.user, body="Lumen message")
    CvParseFactory(owner=other_recruiter)

    rival: RecruiterProfile = RecruiterProfileFactory(nickname="Rival Search")
    JobAssignmentFactory(job=victim_job, recruiter=rival)
    ApplicationFactory(job=victim_job, candidate__owner=rival, candidate__full_name="Rival Person")
    pending: RecruiterProfile = RecruiterProfileFactory(
        nickname="Atlas Hunters", status=RecruiterStatus.PENDING
    )
    return {
        OTHER_ADMIN: other_admin,
        OTHER_RECRUITER: other_recruiter.user,
        PENDING_RECRUITER: pending.user,
        RIVAL: rival.user,
    }


def build_world() -> World:
    company = CompanyFactory(name=f"{MARK} Holdings")
    office = OfficeFactory(company=company, position=0)
    team = TeamFactory(company=company, name=f"{MARK} Team")
    admin = CompanyMembershipFactory(
        company=company, role=CompanyRole.ADMIN, user__full_name=f"{MARK} Admin"
    ).user
    ta_membership = CompanyMembershipFactory(
        company=company,
        role=CompanyRole.TALENT_ACQUISITION,
        team=team,
        user__full_name=f"{MARK} Talent",
    )
    ta = ta_membership.user
    recruiter = RecruiterProfileFactory(
        nickname=f"{MARK} Search", user__full_name=f"{MARK} Recruiter"
    )

    def job(title: str, status: JobStatus, created_by: User) -> Job:
        built: Job = JobFactory(
            company=company,
            created_by=created_by,
            team=team,
            title=f"{MARK} {title}",
            status=status,
            on_marketplace=False,
        )
        return built

    live = job("Role", JobStatus.ACTIVE, admin)
    JobAssignmentFactory(job=live, recruiter=recruiter)

    candidate = CandidateFactory(
        owner=recruiter,
        full_name=f"{MARK} Person",
        cv_file=ContentFile(make_pdf(f"{MARK} Person"), name="cv.pdf"),
        cv_filename="cv.pdf",
    )
    application = ApplicationFactory(job=live, candidate=candidate)
    channel = Channel.objects.get(application=application)  # opened by the submission signal
    hired_application = ApplicationFactory(
        job=live,
        candidate__owner=recruiter,
        candidate__full_name=f"{MARK} Hire",
        stage=Stage.ONBOARDED,
    )
    return World(
        company=company,
        office=office,
        team=team,
        admin=admin,
        ta=ta,
        ta_membership=ta_membership,
        recruiter=recruiter,
        job=live,
        draft_job=job("Draft", JobStatus.DRAFT, ta),
        submitted_job=job("Submitted", JobStatus.SUBMITTED, ta),
        pending_job=job("Pending", JobStatus.PENDING, admin),
        closed_job=job("Closed", JobStatus.CLOSED, admin),
        candidate=candidate,
        application=application,
        channel=channel,
        message=MessageFactory(
            channel=channel,
            author=recruiter.user,
            body=f"{MARK} message",
            attachment=ContentFile(make_pdf(f"{MARK} attachment"), name="offer.pdf"),
            attachment_name="offer.pdf",
        ),
        interview=InterviewFactory(application=application),
        hired_application=hired_application,
        placement=PlacementFactory(application=hired_application),
        approval_request=ApprovalRequestFactory(
            application=application, requested_by=ta, approver=admin
        ),
        note=CandidateNoteFactory(application=application, author=admin, body=f"{MARK} note"),
        comment=JobCommentFactory(job=live, author=recruiter.user, body=f"{MARK} question"),
        change_request=JobChangeRequest.objects.create(
            job=live, requested_by=ta, kind=ChangeKind.CLOSE
        ),
        cv_export=CvExportFactory(
            job=live,
            requested_by=admin,
            application_ids=[application.pk],
            status=CvExportStatus.DONE,
            file=ContentFile(b"zip", name="export.zip"),
            file_count=1,
            expires_at=timezone.now() + timedelta(days=1),
        ),
        cv_parse=CvParseFactory(owner=recruiter),
        jd_parse=JdParseFactory(company=company, uploaded_by=admin),
        notification=NotificationFactory(
            user=admin, payload={"job": {"id": str(live.pk), "title": live.title}}
        ),
        applicant=RecruiterProfileFactory(
            nickname=f"{MARK} Applicant", status=RecruiterStatus.PENDING
        ),
        staff=UserFactory(kind=UserKind.STAFF, is_staff=True, full_name="Hoang Ops"),
        intruders=_intruders(live),
    )


@dataclass(frozen=True)
class Probe:
    """How to reach the victim's object on one route, and who rightly does."""

    kwargs: Callable[[World], dict[str, object]]
    owner: Owner = "admin"
    marketplace: bool = False  # run with settings.MARKETPLACE_ENABLED = True
    no_control: str = ""  # why the owner control is skipped
    shared: bool = False  # about the job itself, so open to every recruiter on it, the rival too


def _job(world: World) -> dict[str, object]:
    return {"pk": world.job.pk}


def _job_id(world: World) -> dict[str, object]:
    return {"job_id": world.job.pk}


def _ops_job(world: World) -> dict[str, object]:
    return {"id": world.job.pk}


def _application(world: World) -> dict[str, object]:
    return {"pk": world.application.pk}


def _candidate(world: World) -> dict[str, object]:
    return {"pk": world.candidate.pk}


def _change_request(world: World) -> dict[str, object]:
    return {"pk": world.change_request.pk}


def _channel(world: World) -> dict[str, object]:
    return {"pk": world.channel.pk}


def _comment(world: World) -> dict[str, object]:
    return {"pk": world.comment.pk}


def _cv_export(world: World) -> dict[str, object]:
    return {"pk": world.cv_export.pk}


def _placement(world: World) -> dict[str, object]:
    return {"pk": world.placement.pk}


def _member(world: World) -> dict[str, object]:
    return {"id": world.ta_membership.pk}


def _team(world: World) -> dict[str, object]:
    return {"id": world.team.pk}


def _ops_company(world: World) -> dict[str, object]:
    return {"company_id": world.company.pk}


def _ops_member(world: World) -> dict[str, object]:
    return {**_ops_company(world), **_member(world)}


def _applicant(world: World) -> dict[str, object]:
    return {"id": world.applicant.pk}


UNLISTED = "victim job is deliberately unlisted"

# URL name -> how to reach the victim's object there.
OBJECT_ROUTES: dict[str, Probe] = {
    # A job
    "job-detail": Probe(_job),
    "job-submit": Probe(lambda world: {"pk": world.draft_job.pk}, owner="ta"),
    "job-withdraw": Probe(lambda world: {"pk": world.submitted_job.pk}, owner="ta"),
    "job-post": Probe(lambda world: {"pk": world.submitted_job.pk}),
    "job-close": Probe(_job),
    "job-reopen": Probe(lambda world: {"pk": world.closed_job.pk}),
    "job-change-requests": Probe(_job),
    "job-comments": Probe(_job, shared=True),
    "job-overview": Probe(_job),
    "job-pipeline": Probe(_job),
    "job-applications": Probe(_job_id),
    "cv-exports": Probe(_job_id),
    "job-submissions": Probe(_job_id, owner="recruiter", shared=True),
    "job-submissions-check": Probe(_job_id, owner="recruiter", shared=True),
    "recruiter-job-detail": Probe(_job, owner="recruiter", shared=True),
    "marketplace-job-detail": Probe(_job, owner="recruiter", marketplace=True, shared=True),
    "marketplace-job-join": Probe(_job, owner="recruiter", marketplace=True, no_control=UNLISTED),
    "marketplace-job-leave": Probe(_job, owner="recruiter", marketplace=True, shared=True),
    "ops-job-detail": Probe(_ops_job, owner="staff"),
    "ops-job-bounty": Probe(_ops_job, owner="staff"),
    "ops-job-distribute": Probe(_ops_job, owner="staff"),
    "ops-job-assignments": Probe(_ops_job, owner="staff"),
    "ops-job-assignment": Probe(
        lambda world: {"id": world.job.pk, "recruiter_id": world.recruiter.pk}, owner="staff"
    ),
    "ops-job-channels": Probe(_ops_job, owner="staff", marketplace=True),
    # An application
    "application-detail": Probe(_application),
    "application-move-forward": Probe(_application),
    "application-interviews": Probe(_application),
    "application-offer": Probe(_application),
    "application-hire": Probe(_application),
    "application-archive": Probe(_application),
    "application-duplicate-review": Probe(_application),
    "application-revert": Probe(_application),
    "application-approvers": Probe(_application),
    "application-approval-requests": Probe(_application),
    "application-notes": Probe(_application),
    "application-feedback": Probe(_application),
    "application-messages": Probe(_application),
    "application-cv": Probe(_application),
    "application-cv-inline": Probe(_application),
    "application-cv-text": Probe(_application),
    "recruiter-submission-detail": Probe(_application, owner="recruiter"),
    "recruiter-submission-cv": Probe(_application, owner="recruiter"),
    # What hangs off an application
    "approval-request-decision": Probe(lambda world: {"pk": world.approval_request.pk}),
    "note-detail": Probe(lambda world: {"pk": world.note.pk}),
    "interview-feedback": Probe(lambda world: {"pk": world.interview.pk}),
    "placement-detail": Probe(_placement),
    "placement-report": Probe(_placement),
    "ops-placement-mark-paid": Probe(_placement, owner="staff"),
    # What hangs off a job
    "change-request-approve": Probe(_change_request),
    "change-request-reject": Probe(_change_request),
    "change-request-withdraw": Probe(_change_request, owner="ta"),
    "job-comment-detail": Probe(_comment, owner="recruiter"),
    "job-comment-hide": Probe(_comment),
    "jd-parse-detail": Probe(lambda world: {"pk": world.jd_parse.pk}),
    # Chat
    "chat-channel": Probe(_channel),
    "chat-messages": Probe(_channel),
    "chat-mentionable": Probe(_channel),
    "chat-read": Probe(_channel),
    "chat-attachment": Probe(lambda world: {"pk": world.message.pk}),
    # Files and the recruiter's own pool
    "cv-export-detail": Probe(_cv_export),
    "cv-export-download": Probe(_cv_export),
    "cv-parse-detail": Probe(lambda world: {"pk": world.cv_parse.pk}, owner="recruiter"),
    "candidate-detail": Probe(_candidate, owner="recruiter"),
    "candidate-cv": Probe(_candidate, owner="recruiter"),
    # A company
    "company-member": Probe(_member),
    "company-member-resend-invite": Probe(_member),
    "company-team": Probe(_team),
    "recruiter-company": Probe(
        lambda world: {"pk": world.company.pk}, owner="recruiter", shared=True
    ),
    "ops-company": Probe(_ops_company, owner="staff"),
    "ops-company-members": Probe(_ops_company, owner="staff"),
    "ops-company-member": Probe(_ops_member, owner="staff"),
    "ops-company-member-resend-invite": Probe(_ops_member, owner="staff"),
    "ops-company-member-lock": Probe(_ops_member, owner="staff"),
    "ops-company-member-unlock": Probe(_ops_member, owner="staff"),
    "ops-company-teams": Probe(_ops_company, owner="staff"),
    "ops-company-team": Probe(lambda world: {**_ops_company(world), **_team(world)}, owner="staff"),
    "ops-recruiter-approve": Probe(_applicant, owner="staff"),
    "ops-recruiter-reject": Probe(_applicant, owner="staff"),
}

# URL name -> why anyone may call it.
PUBLIC_ROUTES: dict[str, str] = {
    "health": "liveness probe; says only that the API is up",
    "health-ready": "readiness probe; says only whether the database and Redis answer",
    "csrf": "sets the CSRF cookie that signing in needs",
    "public-job": "preview of a live job by its unguessable share token",
}

_MEMBERSHIP = "the caller's company membership"
_VISIBLE_JOBS = "jobs_visible_to(caller)"
_RECRUITER = "the caller's approved recruiter profile"
_STAFF = "Sparktal staff only; they see every company"
_FEED = "Notification.user is the caller"

# URL name -> where the scope comes from.
SELF_SCOPED_ROUTES: dict[str, str] = {
    "me": "request.user",
    "notifications": _FEED,
    "notifications-read": _FEED,
    "notifications-unread": _FEED,
    "company": _MEMBERSHIP,
    "company-banner": _MEMBERSHIP,
    "company-complete": _MEMBERSHIP,
    "company-logo": _MEMBERSHIP,
    "company-members": _MEMBERSHIP,
    "company-teams": _MEMBERSHIP,
    "company-home": _VISIBLE_JOBS,
    "company-placements": _VISIBLE_JOBS,
    "company-queue": _VISIBLE_JOBS,
    "company-talent-pool": _VISIBLE_JOBS,
    "company-change-requests": "change_requests_visible_to(caller), company admins only",
    "jobs": _VISIBLE_JOBS,
    "job-counts": _VISIBLE_JOBS,
    "jd-parses": _MEMBERSHIP,
    "jd-parse-availability": "a server setting, for whoever may post a job",
    "application-review-queue": _VISIBLE_JOBS,
    "application-review-queue-count": _VISIBLE_JOBS,
    "approval-requests-waiting": "ApprovalRequest.approver is the caller",
    "chat-channels": "channels_listed_for(caller)",
    "chat-unread-count": "channels_listed_for(caller)",
    "candidates": _RECRUITER,
    "candidate-matches": _RECRUITER,
    "cv-parses": _RECRUITER,
    "marketplace-jobs": "marketplace_queryset(caller): live jobs Sparktal listed",
    "recruiter-me": "the caller's recruiter profile, whatever its status",
    "recruiter-jobs": _RECRUITER,
    "recruiter-job-counts": _RECRUITER,
    "recruiter-overview": _RECRUITER,
    "recruiter-placements": _RECRUITER,
    "recruiter-submissions": _RECRUITER,
    "recruiter-vault": _RECRUITER,
    "ops-overview": _STAFF,
    "ops-jobs": _STAFF,
    "ops-companies": _STAFF,
    "ops-recruiters": _STAFF,
    "ops-placements": _STAFF,
}

# Self-scoped GETs that answer with totals, where a leak can show in a number and in no name ->
# the totals above zero that each person of the world gets. Whoever is left out gets none: zeros,
# or a refusal. `ops-overview` and `recruiter-overview` also list jobs; the lists are not totals,
# and are read for names like any other answer.
TOTALS: dict[str, dict[str, dict[str, int]]] = {
    "application-review-queue-count": {"admin": {"count": 2}, OTHER_ADMIN: {"count": 1}},
    "chat-unread-count": {"admin": {"unread": 1}, OTHER_ADMIN: {"unread": 1}},
    "job-counts": {
        "admin": {"active": 1, "submitted": 1, "pending": 1, "closed": 1},
        OTHER_ADMIN: {"active": 1},
    },
    "notifications-unread": {"admin": {"count": 1}},
    "ops-overview": {
        "staff": {
            "companies": 2,
            "active_jobs": 2,
            "queued_jobs": 1,
            "pending_recruiters": 2,
            "cvs_submitted": 4,
            "hires": 1,
        }
    },
    "recruiter-job-counts": {
        "recruiter": {"open": 1},
        OTHER_RECRUITER: {"open": 1},
        RIVAL: {"open": 1},
    },
    "recruiter-overview": {
        "recruiter": {"current_jobs": 1, "cv_sent": 2, "cv_screened": 1},
        OTHER_RECRUITER: {"current_jobs": 1, "cv_sent": 1},
        RIVAL: {"current_jobs": 1, "cv_sent": 1},
    },
    # `commission_estimate` of the one hire: `JobFactory`'s 18% of a year at the middle of
    # 45 and 60 million a month.
    "recruiter-vault": {"recruiter": {"onboarded": 113_400_000}},
}

# Self-scoped GETs that show nothing of the victim even to the victim -> why.
NO_CONTROL: dict[str, str] = {
    "jd-parse-availability": "answers with a server setting, no rows",
    "marketplace-jobs": UNLISTED,
}
