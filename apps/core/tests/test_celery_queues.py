"""Three queues, two workers: every routed queue needs a consumer, and beat runs in one of them."""

import os
import re
import subprocess
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest
import yaml
from django.conf import settings
from django.core.mail import EmailMultiAlternatives

from apps.core.mail import send_email_async
from apps.core.tasks import send_email_task
from config.celery import app
from config.settings import base

ROUTES = {
    "candidates.parse_cv": "llm",
    "jobs.parse_jd": "llm",
    "core.send_email": "io",
    "notifications.push": "io",
    "chat.broadcast_message": "io",
    "exports.build_cv_export": "default",
}


def services() -> dict[str, Any]:
    compose = yaml.safe_load((settings.BASE_DIR / "compose.prod.yaml").read_text())
    declared: dict[str, Any] = compose["services"]
    return declared


def compose_defaults() -> dict[str, str]:
    """`NAME: default` of every `${NAME:-default}` in the production Compose file."""
    source = (settings.BASE_DIR / "compose.prod.yaml").read_text()
    return dict(re.findall(r"\$\{(\w+):-([^}]*)\}", source))


def io_start_script() -> str:
    """What the shell of worker-io runs, with the defaults Compose fills in."""
    shell, flag, script = services()["worker-io"]["command"]
    assert (shell, flag) == ("sh", "-c")
    return re.sub(r"\$\{\w+:-([^}]*)\}", r"\1", script)


def schedule_file(directory: Path, suffix: str, age_minutes: int) -> Path:
    path = directory / f"celerybeat-schedule{suffix}"
    path.touch()
    then = time.time() - age_minutes * 60
    os.utime(path, (then, then))
    return path


@pytest.mark.parametrize(("task", "queue"), ROUTES.items())
def test_task_is_routed(task: str, queue: str) -> None:
    assert app.amqp.router.route({}, task)["queue"].name == queue


def test_every_routed_queue_has_a_consumer() -> None:
    consumed = {
        queue
        for service in services().values()
        for found in re.findall(r"-Q (\S+)", str(service.get("command", "")))
        for queue in found.split(",")
    }
    assert {"default"} | {r["queue"] for r in settings.CELERY_TASK_ROUTES.values()} <= consumed


def test_a_worker_without_a_queue_list_reads_every_queue() -> None:
    # `-Q` is only in the production Compose file. A worker started by hand, or by a command that
    # forgets it, must not leave mail and CVs waiting.
    queues = app.amqp.Queues(settings.CELERY_TASK_QUEUES)

    assert {"default", "llm", "io", "celery"} == set(queues.consume_from)
    # Bound to one shared key, each message would go to all four.
    assert {name: (q.exchange.name, q.routing_key) for name, q in queues.items()} == {
        name: (name, name) for name in queues
    }


def test_the_io_worker_has_threads_to_spare_for_a_mail_server_that_hangs() -> None:
    assert "--concurrency=8 " in io_start_script()


@pytest.mark.parametrize(
    "knob",
    [
        "CELERY_WORKER_CONCURRENCY",
        "CELERY_IO_CONCURRENCY",
        "WORKER_MEM_LIMIT",
        "IO_WORKER_MEM_LIMIT",
    ],
)
def test_the_example_env_names_each_worker_knob_with_its_default(knob: str) -> None:
    example = (settings.BASE_DIR / ".env.production.example").read_text().splitlines()

    assert f"# {knob}={compose_defaults()[knob]}" in example


def test_beat_is_embedded_in_the_io_worker() -> None:
    assert "beat" not in services()
    command = io_start_script()
    for part in ("-Q io", "-P threads", " -B ", "--schedule /tmp/celerybeat-schedule"):
        assert part in command


def test_postgres_totals_query_times_and_logs_no_statement() -> None:
    command = services()["postgres"]["command"]

    assert "shared_preload_libraries=pg_stat_statements" in command
    # Django binds values on the client, so a logged statement holds personal data: no log of slow
    # ones, and an error is logged without its statement and without the DETAIL that quotes a row.
    assert "log_min_duration_statement" not in command
    assert "-c log_min_error_statement=panic" in command
    assert "-c log_error_verbosity=terse" in command


def test_a_restart_does_not_read_as_a_dead_beat(tmp_path: Path) -> None:
    # /tmp survives a restart of the container: the start refreshes what the last run left there.
    old = schedule_file(tmp_path, "-wal", age_minutes=60)
    celery = tmp_path / "celery"
    celery.write_text('#!/bin/sh\necho "celery $*"\n')
    celery.chmod(0o755)

    done = subprocess.run(
        ["sh", "-c", io_start_script().replace("/tmp", str(tmp_path))],
        env={"PATH": f"{tmp_path}:{os.environ['PATH']}"},
        capture_output=True,
        text=True,
        check=True,
    )

    assert done.stdout.startswith("celery -A config worker")
    assert time.time() - old.stat().st_mtime < 60


@pytest.mark.parametrize(
    ("ages", "ping_status", "healthy", "killed"),
    [
        # In WAL mode only the -wal and -shm files of a running beat move.
        pytest.param({"": 60, "-wal": 1}, 0, True, False, id="beat-and-worker-alive"),
        pytest.param({"-wal": 1}, 1, False, False, id="ping-fails-redis-away"),
        pytest.param({"": 60, "-wal": 46}, 0, False, True, id="beat-stopped-writing"),
        pytest.param({"-wal": 46}, 1, False, True, id="stale-and-ping-fails"),
        pytest.param({}, 0, False, False, id="no-file-yet"),
    ],
)
def test_io_health_check(
    tmp_path: Path, ages: dict[str, int], ping_status: int, healthy: bool, killed: bool
) -> None:
    for suffix, age in ages.items():
        schedule_file(tmp_path, suffix, age)
    kind, check = services()["worker-io"]["healthcheck"]["test"]
    assert kind == "CMD-SHELL"
    # Shell functions stand in for the two commands that leave the shell; $$ is Compose's "$".
    stubs = f'celery() {{ return {ping_status}; }}; kill() {{ echo "kill $*"; }}; '
    script = stubs + check.replace("$$", "$").replace("/tmp", str(tmp_path))

    done = subprocess.run(["sh", "-c", script], capture_output=True, text=True, check=False)

    assert (done.returncode == 0) is healthy
    assert done.stdout == ("kill -TERM 1\n" if killed else "")


@pytest.mark.parametrize("script", ["deploy.sh", "deploy-staging.sh"])
def test_the_deploy_scripts_look_for_the_io_command(script: str) -> None:
    # They refuse a VPS override by this text of `compose config`: it must match the real command.
    source = (settings.BASE_DIR / "scripts" / script).read_text()
    pattern = re.search(r'-e "(exec celery [^"]+)"', source)
    assert pattern, f"{script} has no pattern for the command"
    assert re.search(pattern[1], io_start_script())


def test_mail_has_a_socket_timeout() -> None:
    # The threads pool of worker-io has no time limits: this is what ends a stalled send.
    assert settings.EMAIL_TIMEOUT


def test_the_broker_connection_has_timeouts_and_at_most_one_reconnect() -> None:
    # Publishing happens inside requests. Without these a Redis that accepts and never answers,
    # or a host that is gone, holds the request for ever.
    options = app.conf.broker_transport_options
    assert 0 < options["socket_connect_timeout"] <= 5
    assert 0 < options["socket_timeout"] <= 10
    # Without a cap, a publish with retry=False still retries a refused connection for 6 s.
    assert options["max_retries"] == 1
    assert options["interval_start"] == 0


def test_the_mail_publish_is_not_retried() -> None:
    # A retried publish sends the message again after Redis's socket already took it: a stalled
    # broker then queues two copies of one email.
    message = EmailMultiAlternatives("Subject", "Body", "from@test.local", ["to@test.local"])

    with mock.patch.object(send_email_task, "apply_async") as apply_async:
        send_email_async(message)

    apply_async.assert_called_once_with(kwargs=mock.ANY, retry=False)
    assert apply_async.call_args.kwargs["kwargs"]["to"] == ["to@test.local"]


def test_the_cache_cannot_wait_for_ever() -> None:
    # Every throttled request reads the cache first: without these a silent Redis holds it for ever.
    options = base.CACHES["default"]["OPTIONS"]
    assert 0 < options["SOCKET_CONNECT_TIMEOUT"] <= 5
    assert 0 < options["SOCKET_TIMEOUT"] <= 10
