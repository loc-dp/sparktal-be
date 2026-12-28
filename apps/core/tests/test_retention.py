"""Old rows are deleted for good, and an export whose build died is failed.

Every purge is checked on both sides of its cutoff, and against the one history it must never
touch: an application's, which is the stage timeline the product shows.
"""

import threading
import time
import zipfile
from collections.abc import Callable
from datetime import timedelta
from functools import partial
from typing import Any, cast

import pytest
from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import Storage
from django.db import connection, transaction
from django.db.models import QuerySet
from django.db.models.signals import post_delete
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from apps.accounts.models import User
from apps.candidates.models import Application, Stage
from apps.candidates.tests.factories import ApplicationFactory
from apps.companies.models import Company
from apps.core import purge
from apps.core.purge import delete_in_batches
from apps.exports.constants import EXPORT_STALE_AFTER, EXPORT_TTL
from apps.exports.models import CvExport, CvExportStatus
from apps.exports.tasks import (
    build_cv_export,
    fail_stale_cv_exports,
    purge_expired_cv_exports,
)
from apps.exports.tests.factories import CvExportFactory
from apps.jobs.models import Job
from apps.jobs.tasks import purge_old_history
from apps.notifications.models import Notification
from apps.notifications.tasks import (
    GUARANTEE_WARNING_DAYS,
    OFFER_LAPSED_DAYS,
    OFFER_WARNING_DAYS,
    purge_old_notifications,
)
from apps.notifications.tests.factories import NotificationFactory
from config.celery import app

pytestmark = pytest.mark.django_db

DID_NOT_FINISH = "The export did not finish. Please try again."
# How far from a cutoff the rows "just inside" and "just past" it sit.
MARGIN = timedelta(minutes=1)


def days(count: int) -> timedelta:
    return timedelta(days=count)


def notification(*, age: timedelta, read: timedelta | None = None) -> Notification:
    """A row created `age` ago and, when `read` is given, read that long ago."""
    row = cast(Notification, NotificationFactory())
    now = timezone.now()
    Notification.objects.filter(pk=row.pk).update(
        created_at=now - age, read_at=None if read is None else now - read
    )
    return row


def left() -> set[Any]:
    return set(Notification.objects.values_list("pk", flat=True))


def batches_of_two(monkeypatch: pytest.MonkeyPatch, module: str) -> None:
    monkeypatch.setattr(f"{module}.delete_in_batches", partial(delete_in_batches, batch_size=2))


# --- delete_in_batches ------------------------------------------------------------------------


def test_every_matching_row_goes_a_batch_at_a_time() -> None:
    for _ in range(5):
        notification(age=days(2))
    kept = notification(age=timedelta(0))

    with CaptureQueriesContext(connection) as captured:
        removed = delete_in_batches(
            Notification.objects.filter(created_at__lt=timezone.now() - days(1)), batch_size=2
        )

    assert removed == 5
    assert left() == {kept.pk}
    deletes = [query for query in captured if query["sql"].startswith("DELETE")]
    assert len(deletes) == 3


def test_the_delete_keeps_the_filter(monkeypatch: pytest.MonkeyPatch) -> None:
    # A collapsed row is refreshed while unread: one picked as old must not go once it is new.
    row = notification(age=days(2))
    real = QuerySet.delete

    def refreshed_first(queryset: QuerySet[Any]) -> tuple[int, dict[str, int]]:
        Notification.objects.filter(pk=row.pk).update(created_at=timezone.now())
        return real(queryset)

    monkeypatch.setattr(QuerySet, "delete", refreshed_first)

    removed = delete_in_batches(
        Notification.objects.filter(created_at__lt=timezone.now() - days(1))
    )

    assert removed == 0
    assert left() == {row.pk}


def test_a_batch_that_fails_leaves_the_earlier_ones_deleted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for _ in range(5):
        notification(age=days(2))
    real = QuerySet.delete
    calls: list[None] = []

    def second_one_fails(queryset: QuerySet[Any]) -> tuple[int, dict[str, int]]:
        calls.append(None)
        if len(calls) == 2:
            raise RuntimeError("cut short")
        return real(queryset)

    monkeypatch.setattr(QuerySet, "delete", second_one_fails)

    with pytest.raises(RuntimeError):
        delete_in_batches(Notification.objects.all(), batch_size=2)

    # One transaction around all the batches would have brought the first two rows back.
    assert Notification.objects.count() == 3


def test_it_ends_when_the_rows_cannot_be_deleted() -> None:
    for _ in range(5):
        notification(age=days(2))
    with connection.cursor() as cursor:
        cursor.execute(
            "CREATE FUNCTION keep_row() RETURNS trigger LANGUAGE plpgsql "
            "AS 'BEGIN RETURN NULL; END'"
        )
        cursor.execute(
            "CREATE TRIGGER keep_rows BEFORE DELETE ON notifications_notification "
            "FOR EACH ROW EXECUTE FUNCTION keep_row()"
        )

    with CaptureQueriesContext(connection) as captured:
        removed = delete_in_batches(Notification.objects.all(), batch_size=2)

    assert removed == 0
    assert Notification.objects.count() == 5
    assert len([query for query in captured if query["sql"].startswith("DELETE")]) == 1


def test_it_ends_when_new_matching_rows_keep_arriving() -> None:
    for _ in range(5):
        notification(age=days(2))

    def another_arrives(**kwargs: Any) -> None:
        NotificationFactory()

    post_delete.connect(another_arrives, sender=Notification)
    try:
        removed = delete_in_batches(Notification.objects.all(), batch_size=2)
    finally:
        post_delete.disconnect(another_arrives, sender=Notification)

    # As many as matched at the start; the arrivals wait for the next run.
    assert removed == 5
    assert Notification.objects.count() == 5


def test_no_batch_starts_after_the_deadline(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    for _ in range(5):
        notification(age=days(2))
    clock = [1000.0]
    monkeypatch.setattr(purge.time, "monotonic", lambda: clock[0])
    real = QuerySet.delete

    def takes_a_minute(queryset: QuerySet[Any]) -> tuple[int, dict[str, int]]:
        clock[0] += 60
        return real(queryset)

    monkeypatch.setattr(QuerySet, "delete", takes_a_minute)

    removed = delete_in_batches(Notification.objects.all(), batch_size=2)

    # Batches start at 0 s and 60 s; at 120 s the soft time limit is up.
    assert removed == 4
    assert [(record.levelname, record.getMessage()) for record in caplog.records] == [
        (
            "WARNING",
            "The purge of notifications.Notification ran out of time: "
            "1 old rows wait for the next run",
        )
    ]
    caplog.clear()
    assert delete_in_batches(Notification.objects.all(), batch_size=2) == 1
    assert caplog.records == []  # done in time: nothing to say


def test_a_purge_stops_itself_before_the_soft_time_limit() -> None:
    allowed = purge.purge_deadline() - time.monotonic()

    assert 0 < allowed < settings.CELERY_TASK_SOFT_TIME_LIMIT


# --- notifications ----------------------------------------------------------------------------


def test_old_notifications_go_and_those_just_inside_the_window_stay(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    batches_of_two(monkeypatch, "apps.notifications.tasks")
    read_window = days(settings.NOTIFICATION_READ_RETENTION_DAYS)
    window = days(settings.NOTIFICATION_RETENTION_DAYS)
    assert (read_window, window) == (days(180), days(365))
    gone = [
        notification(age=read_window + days(30), read=read_window + MARGIN),
        notification(age=read_window + days(30), read=read_window + days(1)),
        notification(age=read_window + days(30), read=read_window + days(2)),
        notification(age=window + MARGIN),
        notification(age=window + days(1)),
        notification(age=window + days(30)),
        # Read yesterday, but older than a year.
        notification(age=window + days(1), read=days(1)),
    ]
    kept = [
        notification(age=timedelta(0)),
        # Read just under 180 days ago, although created well before that.
        notification(age=read_window + days(100), read=read_window - MARGIN),
        notification(age=window - MARGIN, read=days(1)),
        # Unread: its age beyond 180 days does not matter until 365.
        notification(age=read_window + MARGIN),
        notification(age=read_window + days(100)),
        notification(age=window - MARGIN),
    ]

    removed = purge_old_notifications()

    assert removed == len(gone)
    assert left() == {row.pk for row in kept}


def test_a_scan_stops_looking_long_before_the_purge_reaches_its_rows() -> None:
    """A purged row frees its dedupe key. Only the two scans tell an event again from the data:
    they must be done with it before its row can be old enough to go."""
    offer_is_scanned_for = OFFER_WARNING_DAYS + OFFER_LAPSED_DAYS

    assert offer_is_scanned_for < settings.NOTIFICATION_READ_RETENTION_DAYS
    assert GUARANTEE_WARNING_DAYS < settings.NOTIFICATION_READ_RETENTION_DAYS


# --- history ----------------------------------------------------------------------------------


def aged_history(obj: Job | Company, *ages: timedelta) -> list[int]:
    """One history row of `obj` per age, and no other. Returns their ids, in the order given."""
    obj.history.all().delete()
    ids = []
    for age in ages:
        obj.save()
        row = obj.history.order_by("-history_id")[0]
        obj.history.filter(history_id=row.history_id).update(history_date=timezone.now() - age)
        ids.append(row.history_id)
    return ids


def test_old_job_and_company_history_goes_and_the_rest_stays(
    job: Job, monkeypatch: pytest.MonkeyPatch
) -> None:
    batches_of_two(monkeypatch, "apps.jobs.tasks")
    window = days(settings.HISTORY_RETENTION_DAYS)
    assert window == days(730)
    ages = (window + MARGIN, window + days(1), window + days(400), window - MARGIN, timedelta(0))
    job_rows = aged_history(job, *ages)
    company_rows = aged_history(job.company, *ages)

    removed = purge_old_history()

    assert removed == 6
    assert set(job.history.values_list("history_id", flat=True)) == set(job_rows[3:])
    assert set(job.company.history.values_list("history_id", flat=True)) == set(company_rows[3:])
    assert Job.objects.filter(pk=job.pk).exists()
    assert Company.objects.filter(pk=job.company_id).exists()


def test_no_purge_touches_application_history(job: Job, recruiter_profile: Any) -> None:
    application: Application = ApplicationFactory(job=job, recruiter=recruiter_profile)
    application.stage = Stage.INTERVIEW
    application.save()
    Application.history.all().update(history_date=timezone.now() - days(3000))
    before = list(application.history.values_list("history_id", flat=True))
    assert len(before) == 2

    purge_old_history()
    purge_old_notifications()
    fail_stale_cv_exports()

    assert list(application.history.values_list("history_id", flat=True)) == before


# --- the reaper -------------------------------------------------------------------------------


def export_in(
    status: str, *, created: timedelta, started: timedelta | None = None, **fields: Any
) -> CvExport:
    export = cast(CvExport, CvExportFactory(status=status, **fields))
    now = timezone.now()
    CvExport.objects.filter(pk=export.pk).update(
        created_at=now - created, started_at=None if started is None else now - started
    )
    export.refresh_from_db()
    return export


def test_an_export_running_too_long_is_failed() -> None:
    assert timedelta(minutes=15) == EXPORT_STALE_AFTER
    stale = export_in(CvExportStatus.RUNNING, created=days(1), started=timedelta(minutes=16))

    assert fail_stale_cv_exports() == 1

    stale.refresh_from_db()
    assert stale.status == CvExportStatus.FAILED
    assert stale.error == DID_NOT_FINISH
    assert stale.finished_at is not None
    # So the hourly purge removes the row a day later, as it removed one left running.
    assert stale.expires_at == stale.finished_at + EXPORT_TTL


def test_the_reaper_counts_from_the_claim_and_touches_only_running_rows() -> None:
    hour = timedelta(hours=1)
    fresh = export_in(CvExportStatus.RUNNING, created=hour, started=timedelta(minutes=14))
    queued = export_in(CvExportStatus.QUEUED, created=hour)
    done = export_in(CvExportStatus.DONE, created=hour, started=hour)
    failed = export_in(CvExportStatus.FAILED, created=hour, started=hour, error="boom")

    assert fail_stale_cv_exports() == 0

    for export, status, error in (
        (fresh, CvExportStatus.RUNNING, ""),
        (queued, CvExportStatus.QUEUED, ""),
        (done, CvExportStatus.DONE, ""),
        (failed, CvExportStatus.FAILED, "boom"),
    ):
        export.refresh_from_db()
        assert (export.status, export.error) == (status, error)


def test_a_claim_by_the_old_code_counts_from_the_request() -> None:
    # Code from before `started_at` claims a row without setting it.
    stale = export_in(CvExportStatus.RUNNING, created=timedelta(minutes=16))
    fresh = export_in(CvExportStatus.RUNNING, created=timedelta(minutes=14))

    assert fail_stale_cv_exports() == 1

    stale.refresh_from_db()
    fresh.refresh_from_db()
    assert (stale.status, fresh.status) == (CvExportStatus.FAILED, CvExportStatus.RUNNING)


def test_mark_running_records_the_claim() -> None:
    export = CvExportFactory()

    export.mark_running()

    export.refresh_from_db()
    assert export.started_at is not None


@pytest.fixture
def application(job: Job, recruiter_profile: Any) -> Application:
    return cast(Application, ApplicationFactory(job=job, recruiter=recruiter_profile))


@pytest.fixture
def queued_export(job: Job, company_ta: User, application: Application) -> CvExport:
    export = CvExportFactory(job=job, requested_by=company_ta, application_ids=[application.pk])
    return cast(CvExport, export)


def blob_storage() -> Storage:
    return CvExport._meta.get_field("file").storage


@pytest.fixture
def saved_blobs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The names of the export ZIPs written to storage."""
    storage = blob_storage()
    real = storage.save
    names: list[str] = []

    def save(name: str, content: Any, max_length: int | None = None) -> str:
        names.append(real(name, content, max_length=max_length))
        return names[-1]

    monkeypatch.setattr(storage, "save", save)
    return names


def during_the_build(monkeypatch: pytest.MonkeyPatch, happen: Callable[[], None]) -> None:
    """Call `happen` after the CVs are read and before the ZIP is stored."""
    from apps.exports import tasks

    real = tasks.manifest_csv

    def manifest_csv(*args: Any) -> bytes:
        happen()
        return real(*args)

    monkeypatch.setattr(tasks, "manifest_csv", manifest_csv)


def give_up_on(export: CvExport) -> None:
    CvExport.objects.filter(pk=export.pk).update(started_at=timezone.now() - timedelta(minutes=16))
    assert fail_stale_cv_exports() == 1


def stored(name: str) -> bool:
    return blob_storage().exists(name)


def test_a_claim_records_when_the_build_started(
    queued_export: CvExport, saved_blobs: list[str]
) -> None:
    before = timezone.now()

    assert build_cv_export(str(queued_export.pk)) == CvExportStatus.DONE

    queued_export.refresh_from_db()
    assert queued_export.started_at is not None
    assert before <= queued_export.started_at <= timezone.now()
    assert queued_export.file.name == saved_blobs[0]
    with queued_export.file.open("rb") as handle, zipfile.ZipFile(handle) as archive:
        assert len(archive.namelist()) == 2


def test_a_build_that_ends_after_it_was_given_up_changes_nothing(
    queued_export: CvExport, saved_blobs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    during_the_build(monkeypatch, lambda: give_up_on(queued_export))

    assert build_cv_export(str(queued_export.pk)) == CvExportStatus.FAILED

    queued_export.refresh_from_db()
    assert queued_export.status == CvExportStatus.FAILED
    assert queued_export.error == DID_NOT_FINISH
    assert queued_export.file_count == 0
    assert not queued_export.file
    assert len(saved_blobs) == 1
    assert not stored(saved_blobs[0])


def test_a_build_that_breaks_after_it_was_given_up_keeps_the_first_reason(
    queued_export: CvExport, saved_blobs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def give_up_then_break() -> None:
        give_up_on(queued_export)
        raise RuntimeError("disk full")

    during_the_build(monkeypatch, give_up_then_break)

    assert build_cv_export(str(queued_export.pk)) == CvExportStatus.FAILED

    queued_export.refresh_from_db()
    assert queued_export.error == DID_NOT_FINISH
    assert saved_blobs == []


def test_a_build_whose_row_was_deleted_leaves_no_file(
    queued_export: CvExport, saved_blobs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    during_the_build(monkeypatch, lambda: CvExport.objects.filter(pk=queued_export.pk).delete())

    assert build_cv_export(str(queued_export.pk)) == ""

    assert not stored(saved_blobs[0])


def test_a_result_that_cannot_be_written_leaves_no_file(
    queued_export: CvExport, saved_blobs: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    def mark_done(self: CvExport, *, file_count: int) -> bool:
        raise RuntimeError("database away")

    monkeypatch.setattr(CvExport, "mark_done", mark_done)

    assert build_cv_export(str(queued_export.pk)) == CvExportStatus.FAILED

    queued_export.refresh_from_db()
    assert queued_export.error == "The export could not be built (RuntimeError)."
    assert not stored(saved_blobs[0])


@pytest.mark.parametrize("status", [CvExportStatus.DONE, CvExportStatus.FAILED])
def test_a_finished_export_is_never_finished_again(status: str) -> None:
    export = CvExportFactory(status=status, error="first")

    assert export.mark_done(file_count=3) is False
    assert export.mark_failed("second") is False

    export.refresh_from_db()
    assert (export.status, export.error, export.file_count) == (status, "first", 0)


def test_a_new_export_can_be_asked_for_after_a_reaped_one(
    client_for: Any, company_ta: User, job: Job, application: Application
) -> None:
    reaped = export_in(
        CvExportStatus.RUNNING,
        created=timedelta(minutes=16),
        job=job,
        requested_by=company_ta,
    )
    fail_stale_cv_exports()

    response = client_for(company_ta).post(
        f"/api/v1/jobs/{job.pk}/cv-exports", {"application_ids": []}, format="json"
    )

    assert response.status_code == 202
    assert response.json()["id"] != str(reaped.pk)


# --- the export purge -------------------------------------------------------------------------


def test_the_purge_takes_a_failed_export_that_has_no_expiry() -> None:
    # Code from before `mark_failed` set `expires_at` left such rows for ever.
    now = timezone.now()
    old = CvExportFactory(status=CvExportStatus.FAILED, finished_at=now - EXPORT_TTL - MARGIN)
    recent = CvExportFactory(status=CvExportStatus.FAILED, finished_at=now - EXPORT_TTL + MARGIN)
    done = CvExportFactory(status=CvExportStatus.DONE, finished_at=now - EXPORT_TTL - MARGIN)

    assert purge_expired_cv_exports() == 1

    assert not CvExport.objects.filter(pk=old.pk).exists()
    assert set(CvExport.objects.values_list("pk", flat=True)) == {recent.pk, done.pk}


@pytest.mark.django_db(transaction=True)
def test_the_purge_leaves_an_export_that_finishes_while_it_runs() -> None:
    """The row is picked as stale, and a build writes its result before the purge gets to it: the
    purge waits for that commit, reads the row again and keeps it with its new ZIP."""
    export = export_in(CvExportStatus.RUNNING, created=days(2), started=timedelta(minutes=5))
    export.file.save("late.zip", ContentFile(b"zip"))
    removed: list[int] = []

    def purge_in_its_own_connection() -> None:
        try:
            removed.append(purge_expired_cv_exports())
        finally:
            connection.close()

    purging = threading.Thread(target=purge_in_its_own_connection)
    try:
        with transaction.atomic():
            assert export.mark_done(file_count=1)
            purging.start()  # still sees the row as running and two days old
            wait_for_a_blocked_query()
    finally:
        purging.join(15)

    assert removed == [0]
    export.refresh_from_db()
    assert export.status == CvExportStatus.DONE
    assert stored(export.file.name)


def wait_for_a_blocked_query() -> None:
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        with connection.cursor() as cursor:
            # A transaction would otherwise read one snapshot of the activity again and again.
            cursor.execute("SELECT pg_stat_clear_snapshot()")
            cursor.execute(
                "SELECT count(*) FROM pg_stat_activity"
                " WHERE datname = current_database() AND wait_event_type = 'Lock'"
            )
            if cursor.fetchone()[0]:
                return
        time.sleep(0.05)
    pytest.fail("the purge never waited for the row")


# --- beat -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("task", "minute", "hour"),
    [
        ("notifications.purge_old_notifications", {40}, {3}),
        ("jobs.purge_old_history", {50}, {3}),
        ("exports.fail_stale_cv_exports", set(range(0, 60, 10)), set(range(24))),
    ],
)
def test_beat_runs_it_on_the_default_queue(task: str, minute: set[int], hour: set[int]) -> None:
    (entry,) = [entry for entry in settings.CELERY_BEAT_SCHEDULE.values() if entry["task"] == task]

    assert (entry["schedule"].minute, entry["schedule"].hour) == (minute, hour)
    assert entry["schedule"].day_of_week == set(range(7))
    assert app.amqp.router.route({}, task)["queue"].name == "default"
    app.loader.import_default_modules()
    assert task in app.tasks
