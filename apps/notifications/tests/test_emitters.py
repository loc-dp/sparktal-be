"""The emitters at their domain hook points: who is told, what the row says, and what undoes it."""

from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast

import pytest
from django.core.files.base import ContentFile
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.core.testing.pdf import make_pdf
from apps.hiring.workflow import archive, make_offer, mark_hired, request_approval
from apps.jobs.comments import add_comment
from apps.jobs.models import Job
from apps.jobs.tests.factories import JobAssignmentFactory, JobFactory, add_viewer
from apps.notifications import emitters
from apps.notifications.models import Notification
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

NOTES = {"reason_for_leaving": "Limited growth", "motivation": "Larger projects"}


@pytest.fixture
def application(joined_job: Job, recruiter_profile: RecruiterProfile) -> Application:
    return cast(
        Application,
        ApplicationFactory(
            job=joined_job,
            candidate=CandidateFactory(owner=recruiter_profile, full_name="Phạm Minh Quân"),
            recruiter=recruiter_profile,
            stage=Stage.NEW,
        ),
    )


@pytest.fixture
def ta_client(company_ta: User, client_for: Callable[[User], APIClient]) -> APIClient:
    return client_for(company_ta)


def kinds_for(user: User) -> list[str]:
    return list(Notification.objects.filter(user=user).values_list("kind", flat=True))


def submit(client: APIClient, job: Job, candidate: Any) -> Any:
    return client.post(
        f"/api/v1/jobs/{job.pk}/submissions",
        {
            "candidate_id": str(candidate.pk),
            **NOTES,
            "cv_file": ContentFile(make_pdf("Candidate CV"), name="candidate.pdf"),
        },
        format="multipart",
    )


def test_submit_emits_new_cv_to_viewers_only(
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
    joined_job: Job,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    candidate = CandidateFactory(owner=recruiter_profile, full_name="Lê Thu Hà")
    with django_capture_on_commit_callbacks(execute=True):
        assert submit(recruiter_client, joined_job, candidate).status_code == 201

    # The creator and the admin see the job; the hiring manager has no viewer row.
    assert kinds_for(company_ta) == ["new_cv"]
    assert kinds_for(company_admin) == ["new_cv"]
    assert kinds_for(company_hm) == []
    assert kinds_for(recruiter_profile.user) == []
    row = Notification.objects.get(user=company_ta)
    application = Application.objects.get(job=joined_job)
    assert row.payload == {
        "job": {"id": str(joined_job.pk), "title": joined_job.title},
        "application_id": str(application.pk),
        "candidate_name": "Lê Thu Hà",
        "recruiter_nickname": recruiter_profile.nickname,
        "due_on": (timezone.localdate() + timedelta(days=3)).isoformat(),
    }
    assert row.dedupe_key == f"new_cv:{application.pk}"

    # A viewer row is all it takes.
    add_viewer(joined_job, company_hm)
    other = CandidateFactory(owner=recruiter_profile)
    with django_capture_on_commit_callbacks(execute=True):
        assert submit(recruiter_client, joined_job, other).status_code == 201
    assert kinds_for(company_hm) == ["new_cv"]


def test_duplicate_submit_emits_duplicate(
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
    joined_job: Job,
    company_ta: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    rival = RecruiterProfileFactory(nickname="Bluefin Search")
    ApplicationFactory(
        job=JobFactory(company=joined_job.company),
        recruiter=rival,
        candidate=CandidateFactory(owner=rival, email="same@example.com"),
    )
    candidate = CandidateFactory(owner=recruiter_profile, email="same@example.com")
    with django_capture_on_commit_callbacks(execute=True):
        assert submit(recruiter_client, joined_job, candidate).status_code == 201

    assert sorted(kinds_for(company_ta)) == ["duplicate", "new_cv"]
    row = Notification.objects.get(user=company_ta, kind="duplicate")
    # The submitter, never the agency that owns the candidate.
    assert row.payload["recruiter_nickname"] == recruiter_profile.nickname
    assert "Bluefin" not in str(row.payload)


def test_a_failing_emitter_never_breaks_the_request(
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
    joined_job: Job,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def boom(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("push exploded")

    monkeypatch.setattr(emitters, "notify", boom)
    candidate = CandidateFactory(owner=recruiter_profile)
    assert submit(recruiter_client, joined_job, candidate).status_code == 201
    assert Application.objects.filter(job=joined_job).count() == 1
    assert "Could not emit emit_new_cv" in caplog.text


def test_question_and_answer_emit_to_opposite_side(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    other_recruiter = RecruiterProfileFactory()
    JobAssignmentFactory(job=joined_job, recruiter=other_recruiter)
    unassigned = RecruiterProfileFactory()

    with django_capture_on_commit_callbacks(execute=True):
        question = add_comment(joined_job, recruiter_profile.user, "Is remote allowed  \n  here?")
    assert kinds_for(company_ta) == ["question"]
    assert kinds_for(company_admin) == ["question"]
    assert kinds_for(company_hm) == []
    assert kinds_for(recruiter_profile.user) == []
    row = Notification.objects.get(user=company_ta)
    assert row.payload == {
        "job": {"id": str(joined_job.pk), "title": joined_job.title},
        "excerpt": "Is remote allowed here?",
    }

    with django_capture_on_commit_callbacks(execute=True):
        add_comment(joined_job, company_ta, "Two days a week.", parent=question)
    for recruiter in (recruiter_profile, other_recruiter):
        assert kinds_for(recruiter.user) == ["answer"]
    assert kinds_for(unassigned.user) == []
    # The company side got the one question and nothing for its own answer.
    assert kinds_for(company_ta) == ["question"]
    answer = Notification.objects.get(user=recruiter_profile.user)
    assert "recruiter_nickname" not in answer.payload

    # A recruiter's reply is no answer, and a company comment on its own is no question.
    with django_capture_on_commit_callbacks(execute=True):
        add_comment(joined_job, recruiter_profile.user, "Thanks!", parent=question)
        add_comment(joined_job, company_ta, "Heads up: budget changed.")
    assert Notification.objects.filter(kind__in=["question", "answer"]).count() == 4


def test_only_an_answer_to_a_headhunters_question_notifies_headhunters(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    company_admin: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    staff = UserFactory(kind=UserKind.STAFF, is_staff=True)
    with django_capture_on_commit_callbacks(execute=True):
        announcement = add_comment(joined_job, company_ta, "Budget changed, see the brief.")
        # A colleague replying under the company's own post, and a staff reply, are no answers.
        add_comment(joined_job, company_admin, "Thanks, noted.", parent=announcement)
        add_comment(joined_job, staff, "Ops here.", parent=announcement)
    assert Notification.objects.filter(kind="answer").count() == 0
    assert kinds_for(recruiter_profile.user) == []

    with django_capture_on_commit_callbacks(execute=True):
        question = add_comment(joined_job, recruiter_profile.user, "Is the budget firm?")
        add_comment(joined_job, company_admin, "Yes.", parent=question)
    assert kinds_for(recruiter_profile.user) == ["answer"]


def test_stage_change_notifies_recruiter_and_revert_retracts(
    ta_client: APIClient,
    application: Application,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        moved = ta_client.post(
            f"/api/v1/applications/{application.pk}/move-forward", format="json"
        ).json()
    row = Notification.objects.get(user=recruiter_profile.user)
    assert row.kind == "stage_changed"
    assert row.dedupe_key == f"stage:{moved['action_id']}"
    assert row.payload["stage"] == "screen"
    assert row.payload["candidate_name"] == application.candidate.full_name
    # Company-side detail never reaches a recruiter row.
    assert "recruiter_nickname" not in row.payload

    with django_capture_on_commit_callbacks(execute=True):
        response = ta_client.post(
            f"/api/v1/applications/{application.pk}/revert",
            {"action_id": moved["action_id"]},
            format="json",
        )
    assert response.status_code == 200
    assert not Notification.objects.filter(user=recruiter_profile.user).exists()


def test_a_read_stage_notification_survives_the_revert(
    ta_client: APIClient,
    application: Application,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        moved = ta_client.post(
            f"/api/v1/applications/{application.pk}/move-forward", format="json"
        ).json()
    Notification.objects.filter(user=recruiter_profile.user).update(read_at=timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        ta_client.post(
            f"/api/v1/applications/{application.pk}/revert",
            {"action_id": moved["action_id"]},
            format="json",
        )
    assert Notification.objects.filter(user=recruiter_profile.user).count() == 1


def test_only_commands_that_change_the_stage_notify(
    application: Application,
    company_ta: User,
    company_admin: User,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        request_approval(
            application, requested_by=company_ta, approver=company_admin, note="Skip ahead?"
        )
    assert kinds_for(recruiter_profile.user) == []


def test_non_revertible_changes_are_told_once_each(
    application: Application,
    company_ta: User,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    Application.objects.filter(pk=application.pk).update(stage=Stage.OFFER)
    application.refresh_from_db()
    start = timezone.localdate() + timedelta(days=14)
    with django_capture_on_commit_callbacks(execute=True):
        action = mark_hired(application, start, company_ta)
    assert not action.revertible
    row = Notification.objects.get(user=recruiter_profile.user)
    assert row.payload["stage"] == "onboarded"
    history_id = action.application.history.order_by("-history_date", "-history_id")[0].history_id
    assert row.dedupe_key == f"stage:{application.pk}:{history_id}"


def test_offer_and_archive_notify_with_their_stage(
    application: Application,
    company_ta: User,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    Application.objects.filter(pk=application.pk).update(stage=Stage.INTERVIEW)
    application.refresh_from_db()
    with django_capture_on_commit_callbacks(execute=True):
        offered = make_offer(application, actor=company_ta)
    with django_capture_on_commit_callbacks(execute=True):
        archive(offered.application, "salary", actor=company_ta)
    rows = Notification.objects.filter(user=recruiter_profile.user).order_by("created_at")
    assert [row.payload["stage"] for row in rows] == ["offer", "rejected"]
    assert len({row.dedupe_key for row in rows}) == 2


def test_duplicate_review_notifies_staff(
    ta_client: APIClient,
    application: Application,
    company_ta: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    staff = UserFactory(kind=UserKind.STAFF, is_staff=True)
    inactive = UserFactory(kind=UserKind.STAFF, is_staff=True, is_active=False)
    plain_staff_kind = UserFactory(kind=UserKind.STAFF, is_staff=False)
    first = application
    rival = RecruiterProfileFactory(nickname="Bluefin Search")
    duplicate = ApplicationFactory(
        job=first.job,
        candidate=CandidateFactory(owner=rival, full_name=first.candidate.full_name),
        recruiter=rival,
        is_duplicate=True,
        duplicate_of=first,
    )
    with django_capture_on_commit_callbacks(execute=True):
        response = ta_client.post(f"/api/v1/applications/{duplicate.pk}/duplicate-review")
    assert response.status_code == 200

    assert kinds_for(staff) == ["duplicate_review"]
    assert kinds_for(inactive) == []
    assert kinds_for(plain_staff_kind) == []
    assert kinds_for(company_ta) == []
    row = Notification.objects.get(user=staff)
    assert row.payload["application_id"] == str(duplicate.pk)
    assert row.payload["recruiter_nickname"] == "Bluefin Search"
