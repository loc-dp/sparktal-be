import contextlib
from datetime import timedelta
from typing import Any, cast

import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from celery.schedules import crontab
from django.core.files.base import ContentFile
from django.utils import timezone

from apps.companies.models import Company
from apps.companies.tests.factories import OfficeFactory
from apps.core.documents import MAX_PDF_PAGES
from apps.core.models import LlmUsage
from apps.core.testing.claude import FakeClaude, api_error, http_client, reply
from apps.core.testing.pdf import make_long_pdf, make_pdf
from apps.core.testing.word import make_long_docx
from apps.jobs import jd_parsing
from apps.jobs.models import JdParse, JdParseStatus
from apps.jobs.tasks import (
    JD_PARSE_TTL,
    NOT_A_JD,
    OLD_DOC,
    TRY_LATER,
    UNREADABLE,
    parse_jd,
    purge_stale_jd_parses,
    reap_stuck_jd_parses,
)
from apps.jobs.tests.factories import JdParseFactory

JD = "Kế toán trưởng\nTrách nhiệm\n- Lập báo cáo tài chính"
DOC_MAGIC = b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"


def claude_returns(
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    stop_reason: str = "end_turn",
    **fields: Any,
) -> list[dict[str, Any]]:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.JD_PARSE_MODEL = "claude-sonnet-5-5"
    base: dict[str, Any] = {
        "is_job_description": True,
        "title": "Kế toán trưởng",
        "why_we_need_you": None,
        "why_we_need_you_drafted": False,
        "roles": ["Lập báo cáo tài chính"],
        "qualifications": ["5 năm kinh nghiệm kế toán"],
        "nice_to_have": [],
        "benefits": [],
        "salary": {"minimum": 30_000_000, "maximum": 45_000_000, "currency": "VND", "period": None},
        "pay_basis": "gross",
        "work_model": None,
        "location": None,
        "city": "hcm",
        "skills": ["IFRS"],
        "function": None,
        "reporting_line": [],
        "role_type": None,
        "core_competencies": [],
        "languages": [],
        "probation_expectations": [],
        "interview_rounds_count": None,
        "interview_process_details": [],
        "target_start_date": None,
        "allowances": [],
        "salary_negotiable": None,
        "working_hours": None,
        "work_start": None,
        "work_end": None,
        "working_hours_note": None,
    }

    claude = FakeClaude(
        reply(
            {**base, **fields},
            stop_reason=stop_reason,
            model="claude-sonnet-5-5-20261001",
            input_tokens=2400,
            output_tokens=700,
        )
    )
    monkeypatch.setattr(jd_parsing, "_client", lambda: claude)
    return claude.calls


@pytest.fixture
def attempt(company: Company) -> JdParse:
    return cast(
        JdParse,
        JdParseFactory(company=company, file=ContentFile(make_pdf(JD), name="jd.pdf")),
    )


def waiting_for_retry(attempt: JdParse, retries: int) -> None:
    """The row as the attempts before this one left it."""
    JdParse.objects.filter(pk=attempt.pk).update(attempts=retries)


def test_claude_fields_are_validated_and_stored_with_their_cost(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, bounty_pct=30)

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.DONE
    assert attempt.fields["title"] == "Kế toán trưởng"
    assert attempt.fields["roles"] == "Lập báo cáo tài chính"
    assert (attempt.fields["salary_min"], attempt.fields["salary_max"]) == (30_000_000, 45_000_000)
    assert "bounty_pct" not in attempt.fields
    assert attempt.llm_model == "claude-sonnet-5-5-20261001"
    assert (attempt.input_tokens, attempt.output_tokens) == (2400, 700)
    assert attempt.started_at is not None
    assert attempt.finished_at is not None


@pytest.mark.parametrize("pages", [MAX_PDF_PAGES, MAX_PDF_PAGES + 1], ids=["fits", "long"])
def test_a_long_jd_is_marked_truncated(
    company: Company, monkeypatch: pytest.MonkeyPatch, settings: Any, pages: int
) -> None:
    claude_returns(monkeypatch, settings)
    file = ContentFile(make_long_pdf(JD, pages), name="jd.pdf")
    attempt = cast(JdParse, JdParseFactory(company=company, file=file))

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.DONE
    assert attempt.fields.get("truncated") is (True if pages > MAX_PDF_PAGES else None)


def test_a_long_docx_jd_is_marked_truncated(
    company: Company, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    calls = claude_returns(monkeypatch, settings)
    file = ContentFile(make_long_docx(JD, "Last line of the JD."), name="jd.docx")
    row = JdParseFactory(company=company, file=file, filename="jd.docx")
    attempt = cast(JdParse, row)

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.DONE
    assert attempt.fields["truncated"] is True
    (sent,) = calls[0]["messages"][0]["content"]
    assert "Kế toán trưởng" in sent["text"]
    assert "Last line of the JD." not in sent["text"]


def test_the_office_is_matched_among_the_uploaders_company_offices(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, city="hcm")
    head_office = attempt.company.offices.get()
    OfficeFactory(city="hcm")  # Another company's office in the same city is never a match.

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.fields["office"] == str(head_office.pk)


def test_two_offices_in_the_city_leave_the_office_blank(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, city="hcm")
    OfficeFactory(company=attempt.company, city="hcm", position=1)

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.fields["office"] == ""


def test_an_unusable_reply_fails_but_keeps_its_cost(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, stop_reason="max_tokens")

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.error == UNREADABLE
    assert (attempt.input_tokens, attempt.output_tokens) == (2400, 700)


def test_claude_down_fails_the_parse_and_records_no_cost(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings)
    monkeypatch.setattr(jd_parsing, "_client", lambda: FakeClaude(api_error(529)))
    waiting_for_retry(attempt, 2)

    parse_jd.apply(args=[str(attempt.pk)], retries=2)

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.error == TRY_LATER
    assert attempt.llm_model == ""
    assert (attempt.input_tokens, attempt.output_tokens) == (0, 0)


def claude_steps(monkeypatch: pytest.MonkeyPatch, settings: Any, *steps: Any) -> FakeClaude:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.JD_PARSE_MODEL = "claude-haiku-5-5"
    claude = FakeClaude(*steps)
    monkeypatch.setattr(jd_parsing, "_client", lambda: claude)
    return claude


@pytest.mark.parametrize("status", [None, 429, 500, 529])
def test_a_retryable_error_requeues_the_row(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any, status: int | None
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(status))
    waiting_for_retry(attempt, 1)

    with pytest.raises(Retry) as raised:
        parse_jd.apply(args=[str(attempt.pk)], retries=1)

    assert raised.value.when == 30
    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.QUEUED
    assert (attempt.started_at, attempt.finished_at) == (None, None)
    assert (attempt.fields, attempt.error) == ({}, "")
    assert len(claude.calls) == 1
    row = LlmUsage.objects.get()
    assert (row.outcome, row.attempt) == ("api_error", 2)


@pytest.mark.parametrize("shape", ["bad-request", "not-a-message", "no-usage"])
def test_an_error_a_retry_cannot_fix_fails_at_once(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any, shape: str
) -> None:
    step: Any = {"bad-request": api_error(400), "not-a-message": "<html></html>"}.get(shape)
    if step is None:
        step = reply()
        del step.usage
    claude = claude_steps(monkeypatch, settings, step)

    parse_jd.apply(args=[str(attempt.pk)], retries=0)

    attempt.refresh_from_db()
    assert (attempt.status, attempt.error) == (JdParseStatus.FAILED, UNREADABLE)
    assert len(claude.calls) == 1


def test_a_second_delivery_does_not_call_again(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(529))
    JdParse.objects.filter(pk=attempt.pk).update(status=JdParseStatus.RUNNING, attempts=1)

    parse_jd.apply(args=[str(attempt.pk)], retries=1)

    assert claude.calls == []
    assert not LlmUsage.objects.exists()


def test_a_file_that_is_not_a_jd_fails_with_its_own_message(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, is_job_description=False)

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.error == NOT_A_JD
    assert attempt.fields == {}


def test_an_old_doc_fails_with_a_pointer_to_pdf_without_calling_claude(
    company: Company, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    calls = claude_returns(monkeypatch, settings)
    attempt = JdParseFactory(
        company=company, filename="JD.doc", file=ContentFile(DOC_MAGIC + b"x", name="jd.doc")
    )

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.error == OLD_DOC
    assert calls == []


def test_an_unexpected_error_fails_the_parse(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings)

    def boom(*_: Any) -> None:
        raise RuntimeError("disk gone")

    monkeypatch.setattr("apps.jobs.tasks.normalize_jd", boom)

    parse_jd(str(attempt.pk))

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.error == UNREADABLE


def test_a_deleted_parse_is_skipped(db: None) -> None:
    parse_jd("00000000-0000-0000-0000-000000000000")


def test_stale_parses_and_their_files_are_purged(company: Company) -> None:
    stale = cast(JdParse, JdParseFactory(company=company))
    fresh = cast(JdParse, JdParseFactory(company=company))
    JdParse.objects.filter(pk=stale.pk).update(
        created_at=timezone.now() - JD_PARSE_TTL - timedelta(minutes=1)
    )
    storage, name = stale.file.storage, stale.file.name

    assert purge_stale_jd_parses() == 1
    assert list(JdParse.objects.values_list("pk", flat=True)) == [fresh.pk]
    assert not storage.exists(name)


def test_the_purge_runs_on_the_beat_schedule(settings: Any) -> None:
    tasks = {entry["task"] for entry in settings.CELERY_BEAT_SCHEDULE.values()}

    assert "jobs.purge_stale_jd_parses" in tasks


def minutes_ago(minutes: int) -> Any:
    return timezone.now() - timedelta(minutes=minutes)


@pytest.mark.parametrize(
    "stuck",
    [
        {"status": JdParseStatus.RUNNING, "started_at": minutes_ago(6)},
        {"status": JdParseStatus.QUEUED, "created_at": minutes_ago(11)},
    ],
    ids=["stuck-running", "never-picked-up"],
)
def test_a_stuck_row_is_failed(attempt: JdParse, stuck: dict[str, Any]) -> None:
    JdParse.objects.filter(pk=attempt.pk).update(**stuck)

    assert reap_stuck_jd_parses() == 1

    attempt.refresh_from_db()
    assert (attempt.status, attempt.error) == (JdParseStatus.FAILED, TRY_LATER)
    assert attempt.infra_failure
    assert attempt.finished_at is not None


def test_young_and_finished_rows_are_left_alone(company: Company) -> None:
    rows = [
        {"status": JdParseStatus.RUNNING, "started_at": minutes_ago(4)},
        {"status": JdParseStatus.QUEUED, "created_at": minutes_ago(9)},
        {"status": JdParseStatus.DONE, "started_at": minutes_ago(60)},
        {"status": JdParseStatus.FAILED, "started_at": minutes_ago(60)},
    ]
    for values in rows:
        parse = cast(JdParse, JdParseFactory(company=company))
        JdParse.objects.filter(pk=parse.pk).update(**{"created_at": minutes_ago(60), **values})

    assert reap_stuck_jd_parses() == 0

    assert set(JdParse.objects.values_list("status", flat=True)) == {r["status"] for r in rows}
    assert not JdParse.objects.filter(infra_failure=True).exists()


def test_a_late_delivery_of_a_reaped_row_calls_nothing(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    calls = claude_returns(monkeypatch, settings)
    JdParse.objects.filter(pk=attempt.pk).update(created_at=minutes_ago(11))
    reap_stuck_jd_parses()

    parse_jd.apply(args=[str(attempt.pk)])

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert calls == []


@pytest.mark.parametrize("case", ["good-read", "not-a-jd", "would-retry", "last-attempt"])
def test_a_worker_that_finishes_after_the_reaper_changes_nothing(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any, case: str
) -> None:
    claude_returns(monkeypatch, settings, is_job_description=case != "not-a-jd")
    claude = cast(FakeClaude, jd_parsing._client())
    if case in ("would-retry", "last-attempt"):
        claude.steps = (api_error(529),)
    answer = claude.messages.create
    reaped: list[dict[str, Any]] = []

    def reaped_meanwhile(**kwargs: Any) -> Any:
        JdParse.objects.filter(pk=attempt.pk).update(started_at=minutes_ago(6))
        assert reap_stuck_jd_parses() == 1
        reaped.extend(JdParse.objects.filter(pk=attempt.pk).values())
        return answer(**kwargs)

    claude.messages.create = reaped_meanwhile

    retries = 2 if case == "last-attempt" else 0
    waiting_for_retry(attempt, retries)

    with contextlib.suppress(Retry):
        parse_jd.apply(args=[str(attempt.pk)], retries=retries)

    assert list(JdParse.objects.filter(pk=attempt.pk).values()) == reaped


@pytest.mark.parametrize(
    ("step", "infra_failure"),
    [
        (api_error(529), True),
        (api_error(401), True),
        (api_error(400), False),
        (reply(stop_reason="refusal"), False),
        (reply(text="not json"), False),
    ],
    ids=["529", "401", "400", "refusal", "bad-json"],
)
def test_only_failures_the_document_cannot_cause_are_free(
    attempt: JdParse,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    step: Any,
    infra_failure: bool,
) -> None:
    claude_steps(monkeypatch, settings, step)
    waiting_for_retry(attempt, 2)

    parse_jd.apply(args=[str(attempt.pk)], retries=2)

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert attempt.infra_failure is infra_failure
    assert attempt.error == (TRY_LATER if infra_failure else UNREADABLE)


def test_a_duplicate_message_starts_no_second_chain(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(529))

    for retries in (0, 1):
        with pytest.raises(Retry):
            parse_jd.apply(args=[str(attempt.pk)], retries=retries)
        parse_jd.apply(args=[str(attempt.pk)], retries=retries)  # its copy, during the countdown
        attempt.refresh_from_db()
        assert (attempt.status, attempt.attempts) == (JdParseStatus.QUEUED, retries + 1)
        assert len(claude.calls) == retries + 1
    parse_jd.apply(args=[str(attempt.pk)], retries=2)
    parse_jd.apply(args=[str(attempt.pk)], retries=2)

    attempt.refresh_from_db()
    assert attempt.status == JdParseStatus.FAILED
    assert len(claude.calls) == 3


def test_a_call_cut_by_the_soft_limit_fails_the_parse_and_counts(
    attempt: JdParse, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_steps(monkeypatch, settings)
    monkeypatch.setattr(jd_parsing, "_client", lambda: http_client(SoftTimeLimitExceeded()))

    parse_jd.apply(args=[str(attempt.pk)], retries=0)  # no Retry

    attempt.refresh_from_db()
    assert (attempt.status, attempt.error) == (JdParseStatus.FAILED, UNREADABLE)
    assert not attempt.infra_failure
    assert LlmUsage.objects.get().error_type == "SoftTimeLimitExceeded"


def test_the_reaper_runs_every_two_minutes_on_the_default_queue(settings: Any) -> None:
    entries = settings.CELERY_BEAT_SCHEDULE.values()
    (entry,) = [e for e in entries if e["task"] == "jobs.reap_stuck_jd_parses"]

    assert entry["schedule"] == crontab(minute="*/2")
    assert entry["task"] not in settings.CELERY_TASK_ROUTES
