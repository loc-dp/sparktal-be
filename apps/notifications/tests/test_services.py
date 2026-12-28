from collections.abc import Callable
from datetime import timedelta
from typing import Any
from unittest import mock

import pytest
from django.db import transaction
from django.utils import timezone
from redis.exceptions import ConnectionError as RedisConnectionError
from redis.exceptions import TimeoutError as RedisTimeoutError

from apps.accounts.models import User
from apps.notifications import services
from apps.notifications.kinds import AUDIENCE, EXCERPT_MAX, NotificationKind, excerpt
from apps.notifications.models import Notification
from apps.notifications.services import notify, retract
from apps.notifications.tasks import push_notifications
from apps.notifications.tests.factories import NotificationFactory, make_user
from apps.recruiters.models import RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

OnCommit = Callable[..., Any]


def test_notify_creates_rows_on_commit(django_capture_on_commit_callbacks: OnCommit) -> None:
    first, second = make_user(), make_user()
    with django_capture_on_commit_callbacks() as callbacks:
        notify([first, second], NotificationKind.NEW_CV, {"candidate_name": "Quân"})
        assert Notification.objects.count() == 0
    assert len(callbacks) == 1
    assert Notification.objects.count() == 0
    with django_capture_on_commit_callbacks(execute=True):
        notify([first, second], NotificationKind.NEW_CV, {"candidate_name": "Quân"})
    rows = Notification.objects.order_by("user__email")
    assert {row.user_id for row in rows} == {first.pk, second.pk}
    assert all(row.kind == "new_cv" and row.read_at is None for row in rows)
    assert rows[0].payload == {"candidate_name": "Quân"}


def test_a_rolled_back_transaction_notifies_nobody(
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    user = make_user()
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        try:
            with transaction.atomic():
                notify([user], NotificationKind.NEW_CV, {})
                raise RuntimeError
        except RuntimeError:
            pass
    assert callbacks == []
    assert Notification.objects.count() == 0


def test_inactive_users_and_repeats_are_skipped(
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    active = make_user()
    gone = make_user(is_active=False)
    with django_capture_on_commit_callbacks(execute=True):
        notify([active, gone, active], NotificationKind.NEW_CV, {})
    assert list(Notification.objects.values_list("user_id", flat=True)) == [active.pk]


def test_dedupe_ignores_second(django_capture_on_commit_callbacks: OnCommit) -> None:
    user = make_user()
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.STAGE_CHANGED, {"stage": "screen"}, dedupe_key="stage:1")
        notify([user], NotificationKind.STAGE_CHANGED, {"stage": "offer"}, dedupe_key="stage:1")
        notify([user], NotificationKind.STAGE_CHANGED, {"stage": "offer"}, dedupe_key="stage:2")
    assert Notification.objects.count() == 2
    assert Notification.objects.get(dedupe_key="stage:1").payload == {"stage": "screen"}


def test_dedupe_ignores_a_key_whose_row_was_read(
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    user = make_user()
    NotificationFactory(user=user, dedupe_key="stage:1", read_at=timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.NEW_CV, {}, dedupe_key="stage:1")
    assert Notification.objects.count() == 1


def test_empty_keys_never_collide(django_capture_on_commit_callbacks: OnCommit) -> None:
    user = make_user()
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.NEW_CV, {})
        notify([user], NotificationKind.NEW_CV, {})
    assert Notification.objects.count() == 2


def test_collapse_bumps_unread_count(django_capture_on_commit_callbacks: OnCommit) -> None:
    user = make_user()
    key = "chat:c1"
    with django_capture_on_commit_callbacks(execute=True):
        notify(
            [user], NotificationKind.NEW_MESSAGE, {"excerpt": "one"}, dedupe_key=key, collapse=True
        )
    first = Notification.objects.get()
    assert first.payload == {"excerpt": "one", "count": 1}
    Notification.objects.filter(pk=first.pk).update(created_at=timezone.now() - timedelta(hours=1))
    stamp = Notification.objects.get().created_at
    with django_capture_on_commit_callbacks(execute=True):
        notify(
            [user], NotificationKind.NEW_MESSAGE, {"excerpt": "two"}, dedupe_key=key, collapse=True
        )
        notify(
            [user],
            NotificationKind.NEW_MESSAGE,
            {"excerpt": "three"},
            dedupe_key=key,
            collapse=True,
        )
    row = Notification.objects.get()
    assert row.pk == first.pk
    assert row.payload == {"excerpt": "three", "count": 3}
    assert row.created_at > stamp


def test_collapse_opens_a_new_row_once_the_old_one_is_read(
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    user = make_user()
    key = "chat:c1"
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.NEW_MESSAGE, {}, dedupe_key=key, collapse=True)
        notify([user], NotificationKind.NEW_MESSAGE, {}, dedupe_key=key, collapse=True)
    Notification.objects.update(read_at=timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.NEW_MESSAGE, {}, dedupe_key=key, collapse=True)
    old, new = Notification.objects.order_by("created_at")
    assert (old.payload["count"], old.read_at is not None) == (2, True)
    assert (new.payload["count"], new.read_at) == (1, None)


def test_retract_deletes_unread_only(django_capture_on_commit_callbacks: OnCommit) -> None:
    mine, other = make_user(), make_user()
    unread = NotificationFactory(user=mine, dedupe_key="stage:9")
    NotificationFactory(user=other, dedupe_key="stage:9", read_at=timezone.now())
    kept = NotificationFactory(user=mine, dedupe_key="stage:8")
    with django_capture_on_commit_callbacks(execute=True):
        assert retract(dedupe_key="stage:9") == 1
        assert retract(dedupe_key="stage:nothing") == 0
        assert retract(dedupe_key="") == 0
    assert not Notification.objects.filter(pk=unread.pk).exists()
    assert Notification.objects.filter(dedupe_key="stage:9", read_at__isnull=False).count() == 1
    assert Notification.objects.filter(pk=kept.pk).exists()


def test_every_kind_has_an_audience() -> None:
    assert set(AUDIENCE) == set(NotificationKind.values)
    assert all(AUDIENCE.values())


def test_excerpt_is_one_line_and_short() -> None:
    assert excerpt("a\n  b\tc") == "a b c"
    long = excerpt("word " * 100)
    assert len(long) == EXCERPT_MAX
    assert long.endswith("…")


def test_an_unstorable_payload_never_breaks_the_caller(
    django_capture_on_commit_callbacks: OnCommit, caplog: pytest.LogCaptureFixture
) -> None:
    user = make_user()
    with django_capture_on_commit_callbacks(execute=True):
        notify([user], NotificationKind.NEW_CV, {"bad": {1, 2}})
    assert Notification.objects.count() == 0
    assert "Could not notify user" in caplog.text


def test_one_failing_user_does_not_starve_the_others(
    django_capture_on_commit_callbacks: OnCommit,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first, broken, last = make_user(), make_user(), make_user()
    real_store = services._store

    def store(user: User, *args: Any) -> Notification | None:
        if user.pk == broken.pk:
            raise RuntimeError("boom")
        return real_store(user, *args)

    monkeypatch.setattr(services, "_store", store)
    with django_capture_on_commit_callbacks(execute=True):
        notify([first, broken, last], NotificationKind.NEW_CV, {})
    assert set(Notification.objects.values_list("user_id", flat=True)) == {first.pk, last.pk}


def test_notify_registers_a_robust_commit_hook(
    django_capture_on_commit_callbacks: OnCommit, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[bool] = []
    real = transaction.on_commit

    def spy(func: Any, using: Any = None, robust: bool = False) -> None:
        seen.append(robust)
        real(func, using, robust=robust)

    monkeypatch.setattr(transaction, "on_commit", spy)
    notify([make_user()], NotificationKind.NEW_CV, {})
    assert seen == [True]


def test_retract_leaves_a_row_read_meanwhile(
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    row = NotificationFactory(dedupe_key="stage:5", read_at=timezone.now())
    with django_capture_on_commit_callbacks(execute=True):
        assert retract(dedupe_key="stage:5") == 0
    assert Notification.objects.filter(pk=row.pk).exists()


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(ValueError, match="kind"):
        notify([make_user()], "not_a_kind", {})


def test_a_give_up_after_integrity_errors_is_logged(
    django_capture_on_commit_callbacks: OnCommit,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    from django.db import IntegrityError

    def clash(*args: Any) -> Notification | None:
        raise IntegrityError("duplicate key")

    monkeypatch.setattr(services, "_store_once", clash)
    user = make_user()
    with (
        caplog.at_level("WARNING", logger=services.logger.name),
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([user], NotificationKind.NEW_CV, {}, dedupe_key="cv:9")
    assert Notification.objects.count() == 0
    assert "Gave up notifying" in caplog.text
    assert "cv:9" in caplog.text


def test_the_payload_is_copied_not_kept(django_capture_on_commit_callbacks: OnCommit) -> None:
    user = make_user()
    payload: dict[str, Any] = {"job": {"title": "Backend"}}
    with django_capture_on_commit_callbacks(execute=False) as callbacks:
        notify([user], NotificationKind.NEW_CV, payload)
    payload["job"]["title"] = "Changed"
    payload["extra"] = True
    for callback in callbacks:
        callback()
    assert Notification.objects.get(user=user).payload == {"job": {"title": "Backend"}}


@pytest.mark.parametrize("status", [RecruiterStatus.PENDING, RecruiterStatus.REJECTED])
def test_a_recruiter_who_is_not_approved_is_told_nothing(
    django_capture_on_commit_callbacks: OnCommit,
    monkeypatch: pytest.MonkeyPatch,
    status: RecruiterStatus,
) -> None:
    pushed: list[int] = []
    monkeypatch.setattr(services, "push_to_user", lambda user, event: pushed.append(user.pk))
    approved: User = RecruiterProfileFactory(status=RecruiterStatus.APPROVED).user
    not_approved: User = RecruiterProfileFactory(status=status).user
    company_user = make_user()
    with django_capture_on_commit_callbacks(execute=True):
        notify([approved, not_approved, company_user], NotificationKind.ANSWER, {"excerpt": "x"})
    assert set(Notification.objects.values_list("user_id", flat=True)) == {
        approved.pk,
        company_user.pk,
    }
    assert set(pushed) == {approved.pk, company_user.pk}


def test_rows_exist_before_any_worker_runs(
    django_capture_on_commit_callbacks: OnCommit, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed: list[int] = []
    monkeypatch.setattr(services, "push_to_user", lambda user, event: pushed.append(user.pk))
    users = [make_user(), make_user()]
    with (
        mock.patch.object(push_notifications, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify(users, NotificationKind.NEW_CV, {})

    rows = {str(pk) for pk in Notification.objects.values_list("pk", flat=True)}
    assert len(rows) == 2
    apply_async.assert_called_once_with(args=(mock.ANY,), expires=300, retry=False)
    assert sorted(apply_async.call_args.kwargs["args"][0]) == sorted(rows)
    assert pushed == []


def test_nothing_stored_queues_nothing(django_capture_on_commit_callbacks: OnCommit) -> None:
    user = make_user()
    NotificationFactory(user=user, dedupe_key="cv:1")
    with (
        mock.patch.object(push_notifications, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([user], NotificationKind.NEW_CV, {}, dedupe_key="cv:1")

    apply_async.assert_not_called()


def test_a_down_broker_pushes_the_rows_inline(
    django_capture_on_commit_callbacks: OnCommit, monkeypatch: pytest.MonkeyPatch
) -> None:
    pushed: list[int] = []
    monkeypatch.setattr(services, "push_to_user", lambda user, event: pushed.append(user.pk))
    first, second = make_user(), make_user()
    with (
        mock.patch.object(push_notifications, "apply_async", side_effect=OSError("down")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([first, second], NotificationKind.NEW_CV, {})

    assert sorted(pushed) == sorted([first.pk, second.pk])


def test_push_skips_a_retracted_row(
    django_capture_on_commit_callbacks: OnCommit, monkeypatch: pytest.MonkeyPatch
) -> None:
    sent: list[str] = []
    monkeypatch.setattr(services, "push_to_user", lambda user, event: sent.append(event["type"]))
    with (
        mock.patch.object(push_notifications, "apply_async") as apply_async,
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([make_user()], NotificationKind.NEW_CV, {}, dedupe_key="stage:9")
    with django_capture_on_commit_callbacks(execute=True):
        assert retract(dedupe_key="stage:9") == 1

    # The worker gets to the queued push only now.
    assert push_notifications(*apply_async.call_args.kwargs["args"]) == 0
    assert sent == ["notification.retracted"]


def test_one_unreadable_row_does_not_starve_the_others(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    broken, fine = NotificationFactory(), NotificationFactory()
    pushed: list[int] = []
    monkeypatch.setattr(services, "push_to_user", lambda user, event: pushed.append(user.pk))
    real = services.serialized

    def serialized(row: Notification) -> dict[str, Any]:
        if row.pk == broken.pk:
            raise RuntimeError("boom")
        return real(row)

    monkeypatch.setattr(services, "serialized", serialized)

    assert push_notifications([str(broken.pk), str(fine.pk)]) == 1
    assert pushed == [fine.user_id]
    assert f"Could not push notification {broken.pk}" in caplog.text


def test_a_row_retracted_while_the_others_are_pushed_is_not_sent(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    rows = [NotificationFactory(), NotificationFactory()]
    pushed: list[int] = []

    def push(user: User, event: dict[str, Any]) -> None:
        pushed.append(user.pk)
        # A retract commits while the loop is at its first row.
        Notification.objects.exclude(user=user).delete()

    monkeypatch.setattr(services, "push_to_user", push)

    assert push_notifications([str(row.pk) for row in rows]) == 1
    assert len(pushed) == 1


@pytest.mark.parametrize("error", [RedisTimeoutError, RedisConnectionError, OSError])
def test_the_inline_push_stops_when_redis_does_not_answer(
    django_capture_on_commit_callbacks: OnCommit,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    error: type[Exception],
) -> None:
    layer = mock.Mock(side_effect=error("gone"))
    monkeypatch.setattr(services, "push_to_user", layer)
    with (
        mock.patch.object(push_notifications, "apply_async", side_effect=OSError("down")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([make_user(), make_user(), make_user()], NotificationKind.NEW_CV, {})

    # The request pays for one timeout, not one per recipient; the rows are all stored.
    assert layer.call_count == 1
    assert caplog.text.count("Could not push notification") == 1
    assert Notification.objects.count() == 3


def test_the_inline_push_goes_on_after_the_error_of_one_row(
    django_capture_on_commit_callbacks: OnCommit, monkeypatch: pytest.MonkeyPatch
) -> None:
    layer = mock.Mock(side_effect=[RuntimeError("boom"), None])
    monkeypatch.setattr(services, "push_to_user", layer)
    with (
        mock.patch.object(push_notifications, "apply_async", side_effect=OSError("down")),
        django_capture_on_commit_callbacks(execute=True),
    ):
        notify([make_user(), make_user()], NotificationKind.NEW_CV, {})

    assert layer.call_count == 2


def test_only_rows_that_were_really_pushed_are_counted(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rows = [NotificationFactory() for _ in range(3)]
    layer = mock.Mock(side_effect=[None, RedisTimeoutError("gone"), None])
    monkeypatch.setattr(services, "push_to_user", layer)

    assert push_notifications([str(row.pk) for row in rows]) == 2
    assert layer.call_count == 3  # a worker has no client waiting: it tries every row
    assert caplog.text.count("Could not push notification") == 1


@pytest.mark.parametrize(
    ("error", "attempts"),
    [(RedisTimeoutError("gone"), 1), (OSError("gone"), 1), (RuntimeError("boom"), 3)],
    ids=["Redis silent", "Redis away", "another error"],
)
def test_a_retract_waits_out_one_timeout_not_one_per_user(
    django_capture_on_commit_callbacks: OnCommit,
    monkeypatch: pytest.MonkeyPatch,
    error: Exception,
    attempts: int,
) -> None:
    for _ in range(3):
        NotificationFactory(dedupe_key="stage:9")
    layer = mock.Mock(side_effect=error)
    monkeypatch.setattr(services, "push_to_user", layer)

    with django_capture_on_commit_callbacks(execute=True):
        assert retract(dedupe_key="stage:9") == 3

    assert layer.call_count == attempts
    assert not Notification.objects.exists()
