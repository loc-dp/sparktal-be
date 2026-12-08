"""The daily scans: offers that lapse within 2 days, placements whose cam kết ends within 7."""

from datetime import date, timedelta
from typing import Any, cast

import pytest
from django.conf import settings
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.hiring.models import Placement, PlacementOutcome
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job
from apps.notifications.models import Notification
from apps.notifications.tasks import scan_guarantee_ending, scan_offer_expiring
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db


def in_days(days: int) -> date:
    return timezone.localdate() + timedelta(days=days)


def offer(job: Job, recruiter: RecruiterProfile, expires_on: date | None, **fields: Any) -> Any:
    return ApplicationFactory(
        job=job,
        candidate=CandidateFactory(owner=recruiter, full_name="Phạm Minh Quân"),
        recruiter=recruiter,
        stage=fields.pop("stage", Stage.OFFER),
        offer_expires_on=expires_on,
        **fields,
    )


def rows(kind: str) -> list[Notification]:
    return list(Notification.objects.filter(kind=kind))


def run(task: Any, django_capture_on_commit_callbacks: Any) -> int:
    with django_capture_on_commit_callbacks(execute=True):
        return int(task())


def test_scan_offer_expiring_once(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    application = offer(joined_job, recruiter_profile, in_days(2))

    run(scan_offer_expiring, django_capture_on_commit_callbacks)
    run(scan_offer_expiring, django_capture_on_commit_callbacks)

    found = rows("offer_expiring")
    assert {row.user for row in found} == {company_ta, company_admin}  # viewers only
    assert len(found) == 2
    ta_row = Notification.objects.get(user=company_ta)
    assert ta_row.dedupe_key == f"offer_expiring:{application.pk}:{in_days(2).isoformat()}"
    assert ta_row.payload == {
        "job": {"id": str(joined_job.pk), "title": joined_job.title},
        "application_id": str(application.pk),
        "candidate_name": "Phạm Minh Quân",
        "recruiter_nickname": recruiter_profile.nickname,
        "due_on": in_days(2).isoformat(),
    }
    assert not Notification.objects.filter(user=recruiter_profile.user).exists()

    # A new deadline is a new event.
    Application.objects.filter(pk=application.pk).update(offer_expires_on=in_days(1))
    run(scan_offer_expiring, django_capture_on_commit_callbacks)
    assert len(rows("offer_expiring")) == 4


def test_scan_offer_expiring_only_for_live_offers_in_range(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    offer(joined_job, recruiter_profile, in_days(3))  # not yet
    offer(joined_job, recruiter_profile, None)  # no deadline
    # The deadline stays stored after the offer is left, but the candidate is no longer at Offer.
    offer(joined_job, recruiter_profile, in_days(1), stage=Stage.ONBOARDED)
    offer(joined_job, recruiter_profile, in_days(1), stage=Stage.REJECTED)
    live = offer(joined_job, recruiter_profile, in_days(1))

    assert run(scan_offer_expiring, django_capture_on_commit_callbacks) == 1
    assert {row.payload["application_id"] for row in rows("offer_expiring")} == {str(live.pk)}


def test_scan_offer_expiring_reaches_back_two_weeks_only(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    """A deadline that lapsed a while ago is still news; an ancient one is not, so the first run
    after a deploy does not wake up every old offer."""
    recent = offer(joined_job, recruiter_profile, in_days(-14))
    offer(joined_job, recruiter_profile, in_days(-15))
    offer(joined_job, recruiter_profile, in_days(-90))

    assert run(scan_offer_expiring, django_capture_on_commit_callbacks) == 1
    assert {row.payload["application_id"] for row in rows("offer_expiring")} == {str(recent.pk)}


def test_scan_offer_expiring_skips_a_deleted_job(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    django_capture_on_commit_callbacks: Any,
) -> None:
    offer(joined_job, recruiter_profile, in_days(1))
    Job.objects.filter(pk=joined_job.pk).update(deleted_at=timezone.now())
    assert run(scan_offer_expiring, django_capture_on_commit_callbacks) == 0
    assert rows("offer_expiring") == []


def ending_in(days: int, recruiter: RecruiterProfile, job: Job, **fields: Any) -> Placement:
    """A placement whose guarantee ends `days` from today."""
    guarantee_days = job.guarantee_days
    application = ApplicationFactory(
        job=job,
        candidate=CandidateFactory(owner=recruiter, full_name="Trần Quốc Bảo"),
        recruiter=recruiter,
        stage=Stage.ONBOARDED,
    )
    return cast(
        Placement,
        PlacementFactory(
            application=application,
            start_date=in_days(days - guarantee_days),
            guarantee_days=guarantee_days,
            **fields,
        ),
    )


def test_scan_guarantee_ending_both_sides(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    company_admin: User,
    company_hm: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    placement = ending_in(7, recruiter_profile, joined_job)

    run(scan_guarantee_ending, django_capture_on_commit_callbacks)
    run(scan_guarantee_ending, django_capture_on_commit_callbacks)

    found = rows("guarantee_ending")
    assert {row.user for row in found} == {company_ta, company_admin, recruiter_profile.user}
    assert len(found) == 3
    assert {row.dedupe_key for row in found} == {f"guarantee_ending:{placement.pk}"}
    recruiter_row = Notification.objects.get(user=recruiter_profile.user)
    assert recruiter_row.payload == {
        "job": {"id": str(joined_job.pk), "title": joined_job.title},
        "application_id": str(placement.application_id),
        "candidate_name": "Trần Quốc Bảo",
        "due_on": in_days(7).isoformat(),
    }


def test_scan_guarantee_ending_skips_what_is_not_in_guarantee(
    joined_job: Job,
    recruiter_profile: RecruiterProfile,
    company_ta: User,
    django_capture_on_commit_callbacks: Any,
) -> None:
    ending_in(8, recruiter_profile, joined_job)  # too early
    ending_in(0, recruiter_profile, joined_job)  # already passed: ends today means passed
    ending_in(-3, recruiter_profile, joined_job)
    ending_in(5, recruiter_profile, joined_job, outcome=PlacementOutcome.LEFT)
    ending_in(5, recruiter_profile, joined_job, outcome=PlacementOutcome.NO_SHOW)
    PlacementFactory(
        application=ApplicationFactory(
            job=joined_job, recruiter=recruiter_profile, stage=Stage.ONBOARDED
        ),
        start_date=in_days(2),  # has not started
        guarantee_days=5,
    )

    assert run(scan_guarantee_ending, django_capture_on_commit_callbacks) == 0
    assert rows("guarantee_ending") == []


def test_both_scans_run_daily_at_seven_in_ho_chi_minh() -> None:
    schedule = settings.CELERY_BEAT_SCHEDULE
    assert settings.CELERY_TIMEZONE == "Asia/Ho_Chi_Minh"
    for task in ("notifications.scan_offer_expiring", "notifications.scan_guarantee_ending"):
        entry = next(entry for entry in schedule.values() if entry["task"] == task)
        assert (entry["schedule"].hour, entry["schedule"].minute) == ({7}, {0})
