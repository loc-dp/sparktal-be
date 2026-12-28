from datetime import date
from io import StringIO
from typing import Any

import pytest
from allauth.account.models import EmailAddress
from django.contrib.admin.models import ADDITION, LogEntry
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.management import CommandError, call_command
from django.test import override_settings
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, CvParse
from apps.candidates.tests.factories import ApplicationFactory, CvParseFactory
from apps.chat.models import Message
from apps.chat.tests.factories import MessageFactory
from apps.core.models import LlmFeature, LlmTenantKind, LlmUsage
from apps.core.staging_scrub import PLACEHOLDER_NAME, scrub
from apps.hiring.models import CandidateNote, Feedback, StageAction
from apps.hiring.tests.factories import (
    ApprovalRequestFactory,
    CandidateNoteFactory,
    FeedbackFactory,
    PlacementFactory,
)
from apps.notifications.models import Notification
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

STAFF_PASSWORD = "staging-only-Pa55"
KEEP = {"long.mai@sparktal.com"}


@pytest.fixture
def world() -> dict[str, Any]:
    application = ApplicationFactory(
        motivation="Wants to move to Da Nang",
        consultant_note="Strong on Go",
        reason_for_leaving="Commute",
        other_notes="Has a cat",
    )
    candidate = application.candidate
    candidate.dob = date(1990, 1, 2)
    candidate.notes = "Met at a meetup"
    candidate.client_note = "Lives in Thu Duc"
    candidate.cv_file = ContentFile(b"%PDF-1.4 real", name="real.pdf")
    candidate.cv_filename = "Nguyen Van A CV.pdf"
    candidate.save()
    recruiter = application.recruiter
    recruiter.phone = "+84909111222"
    recruiter.bio = "Ten years in tech hiring"
    recruiter.linkedin = "https://linkedin.com/in/someone"
    recruiter.save()
    staff = User.objects.create_user(
        email="long.mai@sparktal.com", full_name="Long Mai", password="prod-password"
    )
    # create_user lower-cases the domain only; an older row can hold any case.
    User.objects.filter(pk=staff.pk).update(email="Long.Mai@Sparktal.com")
    staff.refresh_from_db()
    EmailAddress.objects.create(user=recruiter.user, email=recruiter.user.email, verified=True)
    message = MessageFactory(
        channel__application=application,
        channel__job=application.job,
        channel__recruiter=recruiter,
        attachment=ContentFile(b"%PDF-1.4 chat", name="passport.pdf"),
        attachment_name="passport.pdf",
    )
    parse = CvParseFactory(owner=recruiter, fields={"full_name": "Truong My Hanh"})
    Notification.objects.create(user=staff, kind="mention", payload={"candidate": "Nguyen Van A"})
    LlmUsage.objects.create(
        feature=LlmFeature.CV_PARSE,
        tenant_kind=LlmTenantKind.RECRUITER,
        tenant_id=recruiter.pk,
        parse_id=parse.pk,
        model="claude-haiku-5-5",
        outcome="ok",
    )
    return {
        "application": application,
        "candidate": candidate,
        "recruiter": recruiter,
        "staff": staff,
        "message": message,
        "parse": parse,
    }


def test_refuses_without_flag() -> None:
    with pytest.raises(CommandError, match="STAGING_SCRUB_ALLOWED=true"):
        call_command("scrub_staging", stdout=StringIO())


@override_settings(STAGING_SCRUB_ALLOWED=True)
def test_refuses_without_keep_list_or_password() -> None:
    with (
        override_settings(STAGING_KEEP_EMAILS=[], STAGING_STAFF_PASSWORD=STAFF_PASSWORD),
        pytest.raises(CommandError),
    ):
        call_command("scrub_staging", stdout=StringIO())
    with (
        override_settings(STAGING_KEEP_EMAILS=sorted(KEEP), STAGING_STAFF_PASSWORD=""),
        pytest.raises(CommandError),
    ):
        call_command("scrub_staging", stdout=StringIO())


@override_settings(
    STAGING_SCRUB_ALLOWED=True,
    STAGING_KEEP_EMAILS=sorted(KEEP),
    STAGING_STAFF_PASSWORD=STAFF_PASSWORD,
)
def test_command_runs_and_reports(world: dict[str, Any]) -> None:
    out = StringIO()
    call_command("scrub_staging", stdout=out)
    assert "users=" in out.getvalue()
    assert "llm_usage=1" in out.getvalue()
    world["candidate"].refresh_from_db()
    assert world["candidate"].email.endswith("@example.invalid")


def test_rewrites_emails_except_kept(world: dict[str, Any]) -> None:
    scrub(KEEP, STAFF_PASSWORD)
    recruiter_user = User.objects.get(pk=world["recruiter"].user_id)
    assert recruiter_user.email == f"user-{recruiter_user.pk}@example.invalid"
    assert recruiter_user.full_name == f"User {str(recruiter_user.pk)[:8]}"
    staff = User.objects.get(pk=world["staff"].pk)
    assert staff.email == "Long.Mai@Sparktal.com"
    assert staff.full_name == "Long Mai"
    others = User.objects.exclude(pk=staff.pk)
    assert not others.exclude(email__endswith="@example.invalid").exists()
    address = EmailAddress.objects.get(user=recruiter_user)
    assert address.email == recruiter_user.email


def test_all_passwords_unusable_except_kept_staff(world: dict[str, Any]) -> None:
    scrub(KEEP, STAFF_PASSWORD)
    for user in User.objects.exclude(pk=world["staff"].pk):
        assert not user.has_usable_password()
    staff = User.objects.get(pk=world["staff"].pk)
    assert staff.check_password(STAFF_PASSWORD)
    assert not staff.check_password("prod-password")


def test_candidate_pii_replaced(world: dict[str, Any]) -> None:
    scrub(KEEP, STAFF_PASSWORD)
    candidate = Candidate.objects.get(pk=world["candidate"].pk)
    short = str(candidate.pk)[:8]
    assert candidate.full_name == f"Candidate {short}"
    assert candidate.email == f"candidate-{short}@example.invalid"
    assert not candidate.phone
    assert candidate.dob is None
    assert candidate.notes == ""
    assert candidate.client_note == ""
    assert candidate.cv_filename == PLACEHOLDER_NAME
    # The factory names candidates "Ứng viên <n>": the old name must leave the search index.
    vector = Candidate.objects.values_list("search_vector", flat=True).get(pk=candidate.pk)
    assert "viên" not in str(vector)
    # The new name is indexed. Not the short id: Postgres may split "71e2df58" into "71e2" + "df58".
    assert "'candidate':1" in str(vector)
    application = Application.objects.get(pk=world["application"].pk)
    assert application.cv_filename == PLACEHOLDER_NAME
    for field in ("motivation", "consultant_note", "reason_for_leaving", "other_notes"):
        assert getattr(application, field) == ""
    for row in Application.history.filter(id=application.pk):
        assert row.motivation == ""
        assert row.cv_filename == PLACEHOLDER_NAME
    recruiter = RecruiterProfile.objects.get(pk=world["recruiter"].pk)
    assert not recruiter.phone
    assert recruiter.bio == ""
    assert recruiter.linkedin == ""
    assert CvParse.objects.get(pk=world["parse"].pk).fields == {}
    assert not Notification.objects.exists()


def test_files_point_to_placeholder(world: dict[str, Any]) -> None:
    scrub(KEEP, STAFF_PASSWORD)
    candidate = Candidate.objects.get(pk=world["candidate"].pk)
    application = Application.objects.get(pk=world["application"].pk)
    message = type(world["message"]).objects.get(pk=world["message"].pk)
    parse = CvParse.objects.get(pk=world["parse"].pk)
    key = candidate.cv_file.name
    assert key == application.cv_file.name == message.attachment.name == parse.file.name
    assert message.attachment_name == PLACEHOLDER_NAME
    assert parse.filename == PLACEHOLDER_NAME
    with candidate.cv_file.open("rb") as handle:
        assert handle.read(5) == b"%PDF-"


def test_production_claude_usage_is_removed(world: dict[str, Any]) -> None:
    """Kept, staging's own alert would report production's spend."""
    assert scrub(KEEP, STAFF_PASSWORD).llm_usage == 1
    assert not LlmUsage.objects.exists()


def test_idempotent(world: dict[str, Any]) -> None:
    scrub(KEEP, STAFF_PASSWORD)
    report = scrub(KEEP, STAFF_PASSWORD)
    assert report.candidates == 0
    assert report.applications == 0
    assert report.recruiters == 0
    assert report.notifications == 0
    assert report.notes == 0
    assert report.llm_usage == 0
    assert report.admin_log == 0


def test_free_text_about_people_and_admin_log_removed(world: dict[str, Any]) -> None:
    application = world["application"]
    Application.objects.filter(pk=application.pk).update(rejected_reason="Asked 40M, lives far")
    RecruiterProfile.objects.filter(pk=world["recruiter"].pk).update(review_note="Ex-colleague")
    Message.objects.filter(pk=world["message"].pk).update(body="Message from Hanh: 0909")
    feedback = FeedbackFactory(interview__application=application, body="Nervous, weak SQL")
    note = CandidateNoteFactory(application=application, body="Divorced, wants remote")
    approval = ApprovalRequestFactory(
        application=application, note="Offer 35M", decision_note="Too pricey"
    )
    placement = PlacementFactory(outcome_note="Left after a fight", payout_note="Paid to Mr Binh")
    action = StageAction.objects.create(
        application=application,
        kind="move_forward",
        from_stage="rejected",
        to_stage="screen",
        to_stage_changed_at=timezone.now(),
        from_rejected_reason="Bad attitude",
    )
    LogEntry.objects.create(
        user=world["staff"],
        content_type=ContentType.objects.get_for_model(Candidate),
        object_id=str(world["candidate"].pk),
        object_repr="Nguyen Van A",
        action_flag=ADDITION,
        change_message="Added",
    )

    report = scrub(KEEP, STAFF_PASSWORD)

    assert Application.objects.get(pk=application.pk).rejected_reason == ""
    assert RecruiterProfile.objects.get(pk=world["recruiter"].pk).review_note == ""
    message_pk = world["message"].pk
    assert Message.objects.get(pk=message_pk).body == f"Message {str(message_pk)[:8]}"
    assert Feedback.objects.get(pk=feedback.pk).body == ""
    assert CandidateNote.objects.get(pk=note.pk).body == f"Note {str(note.pk)[:8]}"
    approval.refresh_from_db()
    assert (approval.note, approval.decision_note) == ("", "")
    placement.refresh_from_db()
    assert (placement.outcome_note, placement.payout_note) == ("", "")
    assert StageAction.objects.get(pk=action.pk).from_rejected_reason == ""
    assert not LogEntry.objects.exists()
    assert report.notes >= 7
    assert report.admin_log == 1
