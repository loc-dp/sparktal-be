"""The readiness probe, `/api/v1/health/ready`, and what keeps it and the liveness probe cheap.

The healthy case needs a real Redis at `settings.REDIS_URL`, as CI provides.
"""

import threading
import time
from collections.abc import Iterator
from typing import Any
from unittest import mock

import pytest
from django.db import OperationalError, connections
from rest_framework.test import APIClient

from apps.core import readiness
from apps.core.api import HealthView, ReadyView

READY = "/api/v1/health/ready"
NOWHERE = "redis://127.0.0.1:1/0"  # nothing listens on port 1


@pytest.fixture(autouse=True)
def fresh_checks() -> Iterator[None]:
    readiness.reset_cache()
    yield
    readiness.reset_cache()


@pytest.mark.django_db
def test_ready_returns_200_when_database_and_redis_answer() -> None:
    response = APIClient().get(READY)

    assert response.status_code == 200
    assert response.json() == {"status": "ok", "checks": {"database": "ok", "redis": "ok"}}
    assert response["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_ready_names_database_when_it_is_down() -> None:
    with mock.patch.object(connections["default"], "cursor", side_effect=OperationalError):
        response = APIClient().get(READY)

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "failed", "redis": "ok"},
    }
    assert response["Cache-Control"] == "no-store"


@pytest.mark.django_db
def test_ready_names_redis_when_it_is_down(settings: Any) -> None:
    settings.REDIS_URL = NOWHERE

    response = APIClient().get(READY)

    assert response.status_code == 503
    assert response.json() == {
        "status": "unavailable",
        "checks": {"database": "ok", "redis": "failed"},
    }


@pytest.mark.django_db
def test_ready_body_leaks_no_error_detail(settings: Any, caplog: pytest.LogCaptureFixture) -> None:
    settings.REDIS_URL = NOWHERE

    response = APIClient().get(READY)

    assert set(response.json()) == {"status", "checks"}
    assert set(response.json()["checks"]) == {"database", "redis"}
    assert b"127.0.0.1" not in response.content
    # The reason is for the log, with its traceback.
    [record] = [record for record in caplog.records if record.name == readiness.__name__]
    assert record.levelname == "WARNING"
    assert "redis" in record.getMessage()
    assert record.exc_info is not None


@pytest.mark.django_db
def test_ready_reuses_the_result_for_five_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    real_monotonic = time.monotonic
    with mock.patch.object(readiness, "check_database") as check_database:
        APIClient().get(READY)
        APIClient().get(READY)
        assert check_database.call_count == 1

        monkeypatch.setattr(readiness.time, "monotonic", lambda: real_monotonic() + 6)
        APIClient().get(READY)
        assert check_database.call_count == 2


def test_requests_that_arrive_together_share_one_run_of_the_checks() -> None:
    entered, release = threading.Event(), threading.Event()

    def slow() -> None:
        entered.set()
        release.wait(5)

    with (
        mock.patch.object(readiness, "check_database", side_effect=slow) as check_database,
        mock.patch.object(readiness, "check_redis"),
    ):
        first = threading.Thread(target=readiness.run_checks)
        first.start()
        assert entered.wait(5)
        second = threading.Thread(target=readiness.run_checks)
        second.start()
        second.join(0.2)  # time enough to start checks of its own, if nothing held it back
        release.set()
        first.join(5)
        second.join(5)

    assert check_database.call_count == 1


def test_a_request_does_not_wait_forever_for_checks_that_hang(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert readiness.LOCK_TIMEOUT_SECONDS == 10
    monkeypatch.setattr(readiness, "LOCK_TIMEOUT_SECONDS", 0.05)
    entered, release = threading.Event(), threading.Event()

    def hang() -> None:
        entered.set()
        release.wait(2)

    with (
        mock.patch.object(readiness, "check_database", side_effect=hang),
        mock.patch.object(readiness, "check_redis"),
    ):
        first = threading.Thread(target=readiness.run_checks)
        first.start()
        assert entered.wait(5)
        response = APIClient().get(READY)
        release.set()
        first.join(5)

        assert response.status_code == 503
        assert response.json() == {
            "status": "unavailable",
            "checks": {"database": "failed", "redis": "failed"},
        }
        # Giving up is no result: the run that hung has answered since, and that is what counts.
        assert APIClient().get(READY).status_code == 200


def test_probe_views_are_not_throttled() -> None:
    # Test settings swap the throttle classes, so a request here would prove nothing about
    # production, where the default ones count in Redis.
    assert HealthView.throttle_classes == ()
    assert ReadyView.throttle_classes == ()


def test_database_connect_timeout_is_bounded(settings: Any) -> None:
    assert settings.DATABASES["default"]["OPTIONS"]["connect_timeout"] == 5
