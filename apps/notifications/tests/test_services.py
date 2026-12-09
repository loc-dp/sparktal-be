from collections.abc import Callable
from datetime import timedelta
from typing import Any

import pytest
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.notifications import services
from apps.notifications.kinds import AUDIENCE, EXCERPT_MAX, NotificationKind, excerpt
from apps.notifications.models import Notification
from apps.notifications.services import notify, retract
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
    monkeypatch.setattr(services, "push", lambda user, event: pushed.append(user.pk))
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
