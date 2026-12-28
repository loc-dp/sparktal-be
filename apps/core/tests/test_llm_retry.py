from typing import Any

import pytest
from celery.app.trace import build_tracer
from django.contrib import admin
from django.core.files.base import ContentFile

from apps.candidates import llm_parsing
from apps.candidates.models import CvParse
from apps.candidates.tasks import parse_cv
from apps.candidates.tests.factories import CvParseFactory
from apps.core.documents import ClaudeRead, LlmOutcome
from apps.core.llm_retry import (
    MAX_PARSE_RETRIES,
    MAX_RETRY_AFTER_SECONDS,
    RETRY_COUNTDOWNS,
    is_free_failure,
    retry_countdown,
)
from apps.core.testing.claude import FakeClaude, api_error
from apps.core.testing.pdf import make_pdf
from apps.jobs import jd_parsing
from apps.jobs.models import JdParse
from apps.jobs.tasks import parse_jd
from apps.jobs.tests.factories import JdParseFactory


def failed(*, retryable: bool = True, retry_after: float | None = None) -> ClaudeRead:
    return ClaudeRead(
        fields=None,
        model="claude-haiku-5-5",
        outcome=LlmOutcome.API_ERROR,
        retryable=retryable,
        retry_after=retry_after,
    )


@pytest.mark.parametrize(
    ("reply", "retries", "countdown"),
    [
        (failed(), 0, 10),
        (failed(), 1, 30),
        (failed(), 2, None),
        (failed(retry_after=3), 0, 10),
        (failed(retry_after=24.2), 0, 25),
        (failed(retry_after=25), 0, 25),
        (failed(retry_after=25), 1, 30),
        (failed(retry_after=30), 0, 30),
        (failed(retry_after=31), 0, None),
        (failed(retryable=False), 0, None),
        (None, 0, None),
    ],
)
def test_retry_countdown(reply: ClaudeRead | None, retries: int, countdown: int | None) -> None:
    assert retry_countdown(reply, retries) == countdown


def test_client_timeouts_are_capped(settings: Any) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_TIMEOUT_SECONDS = settings.JD_PARSE_TIMEOUT_SECONDS = 90.0

    cv, jd = llm_parsing._client(), jd_parsing._client()

    assert (cv.timeout, jd.timeout) == (30.0, 50.0)
    assert (cv.max_retries, jd.max_retries) == (0, 0)


def test_a_shorter_timeout_from_the_environment_is_kept(settings: Any) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_TIMEOUT_SECONDS = settings.JD_PARSE_TIMEOUT_SECONDS = 5.0

    assert (llm_parsing._client().timeout, jd_parsing._client().timeout) == (5.0, 5.0)


@pytest.mark.parametrize("make_client", [llm_parsing._client, jd_parsing._client])
def test_one_attempt_and_its_file_work_end_before_the_soft_limit(
    make_client: Any, settings: Any
) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_TIMEOUT_SECONDS = settings.JD_PARSE_TIMEOUT_SECONDS = 90.0
    file_and_database_work = 30

    longest = make_client().timeout + file_and_database_work

    assert longest < settings.CELERY_TASK_SOFT_TIME_LIMIT < settings.CELERY_TASK_TIME_LIMIT


def test_every_retry_has_a_countdown() -> None:
    assert (MAX_PARSE_RETRIES, RETRY_COUNTDOWNS, MAX_RETRY_AFTER_SECONDS) == (2, (10, 30), 30)
    assert len(RETRY_COUNTDOWNS) == MAX_PARSE_RETRIES


@pytest.mark.parametrize("status", [None, 401, 403, 404, 408, 409, 429, 500, 503, 529])
def test_a_failure_the_document_cannot_cause_is_free(status: int | None) -> None:
    read = ClaudeRead(
        fields=None, model="m", outcome=LlmOutcome.API_ERROR, status_code=status, has_usage=False
    )

    assert is_free_failure(read)


@pytest.mark.parametrize(
    "read",
    [
        *(
            ClaudeRead(fields=None, model="m", outcome=LlmOutcome.API_ERROR, status_code=status)
            for status in (400, 413, 422)
        ),
        ClaudeRead(fields=None, model="m", outcome=LlmOutcome.API_ERROR, hit_soft_limit=True),
        ClaudeRead(fields=None, model="m", outcome=LlmOutcome.REFUSAL),
        ClaudeRead(fields=None, model="m", outcome=LlmOutcome.TRUNCATED),
        ClaudeRead(fields=None, model="m", outcome=LlmOutcome.INVALID_OUTPUT, has_usage=False),
        ClaudeRead(fields={}, model="m"),
    ],
    ids=["400", "413", "422", "soft-limit", "refusal", "truncated", "invalid", "ok"],
)
def test_every_other_read_counts(read: ClaudeRead) -> None:
    assert not is_free_failure(read)


@pytest.mark.parametrize("model", [CvParse, JdParse])
def test_the_admin_cannot_edit_what_the_quota_and_the_claim_read(model: Any) -> None:
    readonly = admin.site._registry[model].readonly_fields

    assert {"infra_failure", "attempts"} <= set(readonly)


@pytest.mark.django_db
@pytest.mark.parametrize(
    ("task", "parser", "factory"),
    [(parse_cv, llm_parsing, CvParseFactory), (parse_jd, jd_parsing, JdParseFactory)],
    ids=["cv", "jd"],
)
def test_a_retry_is_published_to_the_queue_its_message_came_from(
    task: Any, parser: Any, factory: Any, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = settings.JD_PARSE_MODEL = "claude-haiku-5-5"
    monkeypatch.setattr(parser, "_client", lambda: FakeClaude(api_error(529)))
    parse = factory(file=ContentFile(make_pdf("Senior Accountant"), name="file.pdf"))
    app, args = task.app, [str(parse.pk)]
    assert app.conf.broker_url == "memory://"
    settings.CELERY_TASK_ALWAYS_EAGER = False  # app.conf reads it live
    assert not app.conf.task_always_eager
    request = {
        "id": "message-1",
        "retries": 0,
        "is_eager": False,
        "args": args,
        "kwargs": {},
        "delivery_info": {"exchange": "llm", "routing_key": "llm"},
    }

    with app.connection() as connection:
        queues = {
            name: queue(connection.default_channel) for name, queue in app.amqp.queues.items()
        }
        for queue in queues.values():
            queue.declare()
            queue.purge()
        # What a worker runs for each message; `apply()` never publishes a retry.
        build_tracer(task.name, task, app=app, eager=False, propagate=False)(
            "message-1", args, {}, request
        )
        published = {name: queue.get(no_ack=True) for name, queue in queues.items()}

    messages = {name: message for name, message in published.items() if message is not None}
    assert set(messages) == {"llm"}
    assert (messages["llm"].headers["task"], messages["llm"].headers["retries"]) == (task.name, 1)
    assert messages["llm"].headers["eta"] is not None
