import contextlib
import io
import uuid
from collections.abc import Callable
from datetime import timedelta
from typing import Any, cast
from unittest import mock

import pytest
from celery.exceptions import Retry, SoftTimeLimitExceeded
from celery.schedules import crontab
from django.core.files.base import ContentFile
from django.utils import timezone
from PIL import Image

from apps.candidates import llm_parsing, tasks
from apps.candidates.models import CvParse, CvParseReader, CvParseStatus
from apps.candidates.tasks import (
    TRY_LATER,
    UNREADABLE,
    parse_cv,
    read_fields,
    reap_stuck_cv_parses,
)
from apps.candidates.tests.factories import CvParseFactory
from apps.core.documents import MAX_PDF_PAGES
from apps.core.models import LlmUsage
from apps.core.testing.claude import FakeClaude, api_error, http_client, reply
from apps.core.testing.pdf import make_long_pdf, make_pdf
from apps.core.testing.word import make_long_docx
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

CV = """Truong My Hanh
Payments Backend Lead

Email: myhanh.truong@gmail.com
Phone: 0909 172 846

Summary
9 years of experience building payment systems.

Skills
Go, Kafka, PostgreSQL
"""


CONTRACT = {
    "full_name",
    "current_title",
    "email",
    "phone",
    "dob",
    "location",
    "is_expat",
    "languages",
    "skills",
    "years_experience",
    "current_salary",
    "expected_salary",
    "source",
}


def test_a_readable_pdf_fills_the_full_contract(recruiter_profile: RecruiterProfile) -> None:
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.DONE
    assert parse.error == ""
    assert parse.finished_at is not None
    assert set(parse.fields) == CONTRACT
    assert parse.fields["full_name"] == "Truong My Hanh"
    assert parse.fields["email"] == "myhanh.truong@gmail.com"
    assert parse.fields["phone"] == "+84909172846"
    assert parse.fields["skills"] == ["Go", "Kafka", "PostgreSQL"]
    assert parse.fields["years_experience"] == 9
    assert parse.fields["source"] == "text"


@pytest.mark.parametrize("reader", [CvParseReader.RULES, CvParseReader.CLAUDE])
def test_a_long_pdf_is_marked_truncated_for_either_reader(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    reader: CvParseReader,
) -> None:
    if reader == CvParseReader.CLAUDE:
        claude_returns(monkeypatch, settings)
    long = ContentFile(make_long_pdf(CV, MAX_PDF_PAGES + 1), name="cv.pdf")
    parse = CvParseFactory(owner=recruiter_profile, file=long)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, reader)
    # A shorter file has no such key: see the contract above.
    assert set(parse.fields) == CONTRACT | {"truncated"}
    assert parse.fields["truncated"] is True


LAST_LINE = "Email: myhanh.truong@gmail.com"


def long_docx_cv(owner: RecruiterProfile, **values: Any) -> CvParse:
    """A DOCX too long to be sent whole, with the email on its last line."""
    data = make_long_docx("Truong My Hanh\nPayments Backend Lead", LAST_LINE)
    file = ContentFile(data, name="cv.docx")
    return cast(CvParse, CvParseFactory(owner=owner, file=file, filename="cv.docx", **values))


def test_a_long_docx_read_by_claude_is_marked_truncated(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    calls = claude_returns(monkeypatch, settings, full_name="Truong My Hanh")
    parse = long_docx_cv(recruiter_profile)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.CLAUDE)
    assert parse.fields["truncated"] is True
    (sent,) = calls[0]["messages"][0]["content"]
    assert "Payments Backend Lead" in sent["text"]
    assert LAST_LINE not in sent["text"]


@pytest.mark.parametrize("claude_down", [False, True], ids=["claude-off", "last-attempt-fails"])
def test_a_long_docx_read_by_the_rules_is_not_truncated(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    claude_down: bool,
) -> None:
    if claude_down:
        claude_steps(monkeypatch, settings, api_error(529))
    parse = long_docx_cv(recruiter_profile, attempts=2)

    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert parse.fields["email"] == "myhanh.truong@gmail.com"  # the rules read it all
    assert "truncated" not in parse.fields


def test_a_file_nothing_can_read_fails_with_the_unreadable_message(
    recruiter_profile: RecruiterProfile,
) -> None:
    # No text layer and no Claude: an empty "done" would read as "nothing to fill".
    parse = CvParseFactory(
        owner=recruiter_profile,
        filename="cv.pdf",
        file=ContentFile(b"%PDF-1.4 truncated", name="cv.pdf"),
    )

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert parse.error == "We couldn't read that CV. Fill the form in yourself."


def test_an_old_doc_file_asks_for_a_pdf(recruiter_profile: RecruiterProfile) -> None:
    # Neither the text reader nor Claude reads Word 97; "re-save it" is something the
    # recruiter can act on, unlike "couldn't read".
    parse = CvParseFactory(
        owner=recruiter_profile,
        filename="cv.doc",
        file=ContentFile(b"\xd0\xcf\x11\xe0 word 97", name="cv.doc"),
    )

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert parse.error == "We can't read old .doc files. Save the CV as PDF and upload it again."


def test_a_missing_blob_fails_with_a_readable_message(
    recruiter_profile: RecruiterProfile,
) -> None:
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))
    parse.file.delete(save=True)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert parse.error == "We couldn't read that CV. Fill the form in yourself."
    assert parse.finished_at is not None


def test_an_unknown_id_is_ignored(recruiter_profile: RecruiterProfile) -> None:
    parse_cv(str(uuid.uuid4()))  # no exception: a retry must not crash the worker

    assert CvParse.objects.count() == 0


def image_pdf() -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (400, 560), "white").save(buffer, "PDF")
    return buffer.getvalue()


NOTHING_FOUND: dict[str, Any] = {
    "is_cv": True,
    "full_name": None,
    "current_title": None,
    "email": None,
    "phone": None,
    "dob": None,
    "location": None,
    "is_expat": None,
    "languages": [],
    "skills": [],
    "jobs": [],
    "years_experience": None,
    "current_salary": None,
    "expected_salary": None,
}


def claude_returns(
    monkeypatch: pytest.MonkeyPatch, settings: Any, **fields: Any
) -> list[dict[str, Any]]:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = "claude-sonnet-5-5"
    claude = FakeClaude(
        reply(
            {**NOTHING_FOUND, **fields},
            model="claude-sonnet-5-5-20261001",
            input_tokens=1200,
            output_tokens=300,
        )
    )
    monkeypatch.setattr(llm_parsing, "_client", lambda: claude)
    return claude.calls


def test_claude_fields_are_used_and_validated(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(
        monkeypatch,
        settings,
        full_name="TRƯƠNG MỸ HẠNH",
        current_title="Payments Backend Lead",
        email="invented@example.com",
        location="hcm",
        skills=["Go", "Kafka"],
        years_experience=9,
    )
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.fields["full_name"] == "Trương Mỹ Hạnh"
    assert parse.fields["location"] == "hcm"
    # Claude's email is not in the PDF text; the regex find wins instead.
    assert parse.fields["email"] == "myhanh.truong@gmail.com"
    assert parse.fields["source"] == "text"


def test_a_scanned_pdf_goes_to_claude_and_is_flagged(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    calls = claude_returns(
        monkeypatch,
        settings,
        full_name="Lê Minh Tú",
        email="tu.le@gmail.com",
        phone="0912 345 678",
    )
    parse = CvParseFactory(
        owner=recruiter_profile, filename="scan.pdf", file=ContentFile(image_pdf(), name="scan.pdf")
    )

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.DONE
    assert calls[0]["messages"][0]["content"][0]["type"] == "document"
    assert parse.fields["source"] == "scanned"
    assert parse.fields["full_name"] == "Lê Minh Tú"
    # No text layer to check against, so a well-formed contact is kept.
    assert parse.fields["email"] == "tu.le@gmail.com"
    assert parse.fields["phone"] == "+84912345678"


def test_claude_down_still_finishes_with_regex_fields(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = "claude-sonnet-5-5"

    monkeypatch.setattr(llm_parsing, "_client", lambda: FakeClaude(api_error(None)))
    parse = queued_cv(recruiter_profile, attempts=2)

    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.DONE
    assert parse.fields["full_name"] == "Truong My Hanh"
    assert parse.fields["skills"] == ["Go", "Kafka", "PostgreSQL"]
    # Nothing answered, so there is no model and nothing to pay for.
    assert parse.reader == CvParseReader.RULES
    assert parse.llm_model == ""
    assert (parse.input_tokens, parse.output_tokens) == (0, 0)


def test_a_scan_with_a_stray_text_stamp_keeps_claudes_contacts(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, email="tu.le@gmail.com", phone="0912 345 678")

    fields, _ = read_fields(b"%PDF-1.4 scan", "scan.pdf", "Scanned with CamScanner")

    assert fields["source"] == "scanned"
    assert fields["email"] == "tu.le@gmail.com"
    assert fields["phone"] == "+84912345678"


def test_a_scan_ignores_contacts_in_its_stray_text_layer(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, full_name="Lê Minh Tú")

    fields, _ = read_fields(b"%PDF-1.4 scan", "scan.pdf", "CamScanner support@camscanner.com")

    assert fields["full_name"] == "Lê Minh Tú"
    assert fields["email"] == ""


def test_claudes_email_beats_a_regex_find_cut_by_a_line_break(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, email="tranvanchung290597@gmail.com")
    text = CV + "\nContact\ntranvanchung290597@gmail.co\nm\n"

    fields, _ = read_fields(b"%PDF-1.4", "cv.pdf", text)

    assert fields["email"] == "tranvanchung290597@gmail.com"


def test_claudes_foreign_phone_is_not_replaced_by_regex_noise(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, phone="+886917962702")
    monkeypatch.setattr(tasks, "guess_fields", lambda _: {"phone": "+8408201020042"})
    text = CV + "\nContact\n+886917962702\nPhone\n08/2010 - 2004\n"

    fields, _ = read_fields(b"%PDF-1.4", "cv.pdf", text)

    assert fields["phone"] == "+886917962702"


def test_a_referees_contacts_never_fill_the_candidates(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    # The CV gives no email or phone of the candidate's own, only the referee's.
    claude_returns(monkeypatch, settings, full_name="Vũ Văn Nam")
    text = "Vu Van Nam\nProduction Manager\n\nReferences\nDr. Hisato Takeda\n"
    text += "takeda.vn@goshukohsan.com\n0904 658 169\n"

    fields, _ = read_fields(b"%PDF-1.4", "cv.pdf", text)

    assert fields["full_name"] == "Vũ Văn Nam"
    assert fields["email"] == ""
    assert fields["phone"] == ""


def test_a_file_that_is_not_a_cv_fails_and_keeps_its_cost(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    # A therapy report for a child still has a name, a date and an address to extract.
    claude_returns(monkeypatch, settings, is_cv=False, full_name="Mai Thế An")
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert parse.error == "That file doesn't look like a CV. Fill the form in yourself."
    assert parse.fields == {}
    assert (parse.input_tokens, parse.output_tokens) == (1200, 300)


def test_a_claude_read_records_the_reader_model_and_tokens(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings, full_name="Trương Mỹ Hạnh")
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.reader == CvParseReader.CLAUDE
    assert parse.llm_model == "claude-sonnet-5-5-20261001"
    assert (parse.input_tokens, parse.output_tokens) == (1200, 300)
    assert parse.started_at is not None
    assert parse.finished_at is not None
    assert parse.started_at <= parse.finished_at


def test_a_rules_read_records_no_model_or_tokens(recruiter_profile: RecruiterProfile) -> None:
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.reader == CvParseReader.RULES
    assert parse.llm_model == ""
    assert (parse.input_tokens, parse.output_tokens) == (0, 0)


def test_an_unusable_claude_reply_falls_back_to_rules_but_keeps_its_cost(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings)
    cut_off = reply(
        stop_reason="max_tokens",
        model="claude-sonnet-5-5-20261001",
        input_tokens=1200,
        output_tokens=4000,
    )
    monkeypatch.setattr(llm_parsing, "_client", lambda: FakeClaude(cut_off))
    parse = CvParseFactory(owner=recruiter_profile, file=ContentFile(make_pdf(CV), name="cv.pdf"))

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.DONE
    assert parse.reader == CvParseReader.RULES
    assert parse.llm_model == "claude-sonnet-5-5-20261001"
    assert (parse.input_tokens, parse.output_tokens) == (1200, 4000)


def test_an_unreadable_scan_keeps_the_cost_of_asking_claude(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(monkeypatch, settings)
    cut_off = reply(
        stop_reason="refusal",
        model="claude-sonnet-5-5-20261001",
        input_tokens=1500,
        output_tokens=10,
    )
    monkeypatch.setattr(llm_parsing, "_client", lambda: FakeClaude(cut_off))
    parse = CvParseFactory(
        owner=recruiter_profile, filename="scan.pdf", file=ContentFile(image_pdf(), name="scan.pdf")
    )

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert parse.reader == ""
    assert (parse.input_tokens, parse.output_tokens) == (1500, 10)


def test_years_come_from_claudes_job_dates_not_its_arithmetic(
    monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_returns(
        monkeypatch,
        settings,
        jobs=[
            {"title": "Backend Engineer", "start": "2015-01", "end": "2020-01"},
            {"title": "Mentor", "start": "2018-01", "end": "2020-01"},
        ],
        years_experience=7,
    )

    fields, _ = read_fields(b"%PDF-1.4", "cv.pdf", CV)

    assert fields["years_experience"] == 5


def claude_steps(monkeypatch: pytest.MonkeyPatch, settings: Any, *steps: Any) -> FakeClaude:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = "claude-haiku-5-5"
    claude = FakeClaude(*steps)
    monkeypatch.setattr(llm_parsing, "_client", lambda: claude)
    return claude


def queued_cv(owner: RecruiterProfile, **values: Any) -> CvParse:
    file = ContentFile(make_pdf(CV), name="cv.pdf")
    return cast(CvParse, CvParseFactory(owner=owner, file=file, **values))


@pytest.mark.parametrize("status", [None, 429, 500, 529])
def test_a_retryable_error_requeues_the_row(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    status: int | None,
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(status))
    parse = queued_cv(recruiter_profile)

    with pytest.raises(Retry) as raised:
        parse_cv.apply(args=[str(parse.pk)], retries=0)

    assert raised.value.when == 10
    parse.refresh_from_db()
    assert parse.status == CvParseStatus.QUEUED
    assert (parse.started_at, parse.finished_at) == (None, None)
    assert (parse.fields, parse.reader, parse.error) == ({}, "", "")
    assert len(claude.calls) == 1
    # The rules have not taken over yet, so there is no fallback row.
    assert LlmUsage.objects.get().outcome == "api_error"


def test_the_last_attempt_falls_back_to_rules(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(529))
    parse = queued_cv(recruiter_profile, attempts=2)

    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert parse.fields["full_name"] == "Truong My Hanh"
    assert len(claude.calls) == 1
    assert {row.attempt for row in LlmUsage.objects.all()} == {3}


@pytest.mark.parametrize(
    "error",
    [api_error(400), api_error(429, {"retry-after": "31"})],
    ids=["bad-request", "asked-to-wait-too-long"],
)
def test_a_bad_request_falls_back_at_once(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    error: Exception,
) -> None:
    claude = claude_steps(monkeypatch, settings, error)
    parse = queued_cv(recruiter_profile)

    parse_cv.apply(args=[str(parse.pk)], retries=0)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert len(claude.calls) == 1


@pytest.mark.parametrize("shape", ["not-a-message", "no-usage"])
def test_an_unusable_200_falls_back_at_once(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    shape: str,
) -> None:
    message: Any = "<html>Bad gateway</html>"
    if shape == "no-usage":
        message = reply()
        del message.usage
    claude = claude_steps(monkeypatch, settings, message)
    parse = queued_cv(recruiter_profile)

    parse_cv.apply(args=[str(parse.pk)], retries=0)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert len(claude.calls) == 1


def test_a_retry_that_succeeds(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    good = reply({**NOTHING_FOUND, "full_name": "Trương Mỹ Hạnh"})
    claude_steps(monkeypatch, settings, api_error(529), good)
    parse = queued_cv(recruiter_profile)

    with pytest.raises(Retry):
        parse_cv.apply(args=[str(parse.pk)], retries=0)
    parse_cv.apply(args=[str(parse.pk)], retries=1)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.CLAUDE)
    assert list(LlmUsage.objects.order_by("id").values_list("attempt", "outcome")) == [
        (1, "api_error"),
        (2, "ok"),
    ]


def test_a_second_delivery_does_not_call_again(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, reply(NOTHING_FOUND))
    parse = queued_cv(recruiter_profile, status=CvParseStatus.RUNNING, attempts=1)

    parse_cv.apply(args=[str(parse.pk)], retries=1)

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.RUNNING
    assert claude.calls == []
    assert not LlmUsage.objects.exists()


def minutes_ago(minutes: int) -> Any:
    return timezone.now() - timedelta(minutes=minutes)


def test_a_row_stuck_running_is_failed(recruiter_profile: RecruiterProfile) -> None:
    parse = queued_cv(recruiter_profile, status=CvParseStatus.RUNNING, started_at=minutes_ago(6))

    assert reap_stuck_cv_parses() == 1

    parse.refresh_from_db()
    assert (parse.status, parse.error) == (CvParseStatus.FAILED, TRY_LATER)
    assert parse.infra_failure
    assert parse.finished_at is not None


def test_a_row_never_picked_up_is_failed(recruiter_profile: RecruiterProfile) -> None:
    parse = queued_cv(recruiter_profile)
    CvParse.objects.filter(pk=parse.pk).update(created_at=minutes_ago(11))

    assert reap_stuck_cv_parses() == 1

    parse.refresh_from_db()
    assert (parse.status, parse.error) == (CvParseStatus.FAILED, TRY_LATER)
    assert parse.infra_failure


def test_young_and_finished_rows_are_left_alone(recruiter_profile: RecruiterProfile) -> None:
    # Claimed late from a long queue: what counts for a running row is when it started.
    running = queued_cv(recruiter_profile, status=CvParseStatus.RUNNING, started_at=minutes_ago(4))
    queued = queued_cv(recruiter_profile)
    done = queued_cv(recruiter_profile, status=CvParseStatus.DONE, started_at=minutes_ago(60))
    failed = queued_cv(recruiter_profile, status=CvParseStatus.FAILED, started_at=minutes_ago(60))
    for parse, age in ((running, 60), (queued, 9), (done, 60), (failed, 60)):
        CvParse.objects.filter(pk=parse.pk).update(created_at=minutes_ago(age))

    assert reap_stuck_cv_parses() == 0

    assert [CvParse.objects.get(pk=p.pk).status for p in (running, queued, done, failed)] == [
        CvParseStatus.RUNNING,
        CvParseStatus.QUEUED,
        CvParseStatus.DONE,
        CvParseStatus.FAILED,
    ]
    assert not CvParse.objects.filter(infra_failure=True).exists()


def test_a_late_delivery_of_a_reaped_row_calls_nothing(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, reply(NOTHING_FOUND))
    parse = queued_cv(recruiter_profile)
    CvParse.objects.filter(pk=parse.pk).update(created_at=minutes_ago(11))
    reap_stuck_cv_parses()

    parse_cv.apply(args=[str(parse.pk)])

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert claude.calls == []


def during_the_call(claude: FakeClaude, act: Callable[[], object]) -> None:
    """Run `act` while the worker waits for Claude's answer."""
    answer = claude.messages.create

    def create(**kwargs: Any) -> Any:
        act()
        return answer(**kwargs)

    claude.messages.create = create


@pytest.mark.parametrize(
    ("step", "retries"),
    [
        (reply(NOTHING_FOUND), 0),
        (reply({**NOTHING_FOUND, "is_cv": False}), 0),
        (reply(stop_reason="max_tokens"), 0),
        (api_error(529), 0),
        (api_error(529), 2),
    ],
    ids=["good-read", "not-a-cv", "rules-read", "would-retry", "last-attempt"],
)
def test_a_worker_that_finishes_after_the_reaper_changes_nothing(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    step: Any,
    retries: int,
) -> None:
    claude = claude_steps(monkeypatch, settings, step)
    parse = queued_cv(recruiter_profile, attempts=retries)
    reaped: list[dict[str, Any]] = []

    def reap() -> None:
        CvParse.objects.filter(pk=parse.pk).update(started_at=minutes_ago(6))
        assert reap_stuck_cv_parses() == 1
        reaped.extend(CvParse.objects.filter(pk=parse.pk).values())

    during_the_call(claude, reap)

    with contextlib.suppress(Retry):
        parse_cv.apply(args=[str(parse.pk)], retries=retries)

    assert list(CvParse.objects.filter(pk=parse.pk).values()) == reaped
    # The call was made, so it is accounted for; the rules' read reached nobody.
    assert LlmUsage.objects.get().outcome != "fallback"


def test_a_parse_deleted_while_being_read_is_dropped(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, reply(NOTHING_FOUND))
    parse = queued_cv(recruiter_profile)
    during_the_call(claude, CvParse.objects.all().delete)

    parse_cv.apply(args=[str(parse.pk)])  # no exception

    assert not CvParse.objects.exists()


@pytest.mark.parametrize(
    ("step", "infra_failure"),
    [
        (api_error(529), True),
        (api_error(401), True),
        (api_error(400), False),
        (reply(stop_reason="refusal"), False),
        (reply(stop_reason="max_tokens"), False),
        (reply(text="not json"), False),
        ("<html></html>", False),
        (reply(NOTHING_FOUND), False),
    ],
    ids=["529", "401", "400", "refusal", "truncated", "bad-json", "not-a-message", "ok"],
)
def test_only_failures_the_document_cannot_cause_are_free(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    step: Any,
    infra_failure: bool,
) -> None:
    claude_steps(monkeypatch, settings, step)
    parse = queued_cv(recruiter_profile, attempts=2)

    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.DONE
    assert parse.infra_failure is infra_failure


@pytest.mark.parametrize(
    ("step", "error"),
    [
        (api_error(529), TRY_LATER),
        (api_error(None), TRY_LATER),
        (api_error(401), TRY_LATER),
        (api_error(400), UNREADABLE),
        (reply(stop_reason="refusal"), UNREADABLE),
    ],
    ids=["529", "no-connection", "401", "400", "refusal"],
)
def test_a_scan_claude_did_not_answer_for_says_to_try_later(
    recruiter_profile: RecruiterProfile,
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    step: Any,
    error: str,
) -> None:
    claude_steps(monkeypatch, settings, step)
    scan = ContentFile(image_pdf(), name="scan.pdf")
    parse = CvParseFactory(owner=recruiter_profile, filename="scan.pdf", file=scan, attempts=2)

    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert (parse.status, parse.error) == (CvParseStatus.FAILED, error)
    assert parse.infra_failure is (error == TRY_LATER)


def test_a_duplicate_message_starts_no_second_chain(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, api_error(529))
    parse = queued_cv(recruiter_profile)

    for retries in (0, 1):
        with pytest.raises(Retry):
            parse_cv.apply(args=[str(parse.pk)], retries=retries)
        parse_cv.apply(args=[str(parse.pk)], retries=retries)  # its copy, during the countdown
        parse.refresh_from_db()
        assert (parse.status, parse.attempts) == (CvParseStatus.QUEUED, retries + 1)
        assert len(claude.calls) == retries + 1
    parse_cv.apply(args=[str(parse.pk)], retries=2)
    parse_cv.apply(args=[str(parse.pk)], retries=2)

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert len(claude.calls) == 3


def test_a_call_cut_by_the_soft_limit_falls_back_and_counts(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude_steps(monkeypatch, settings)
    monkeypatch.setattr(llm_parsing, "_client", lambda: http_client(SoftTimeLimitExceeded()))
    parse = queued_cv(recruiter_profile)

    parse_cv.apply(args=[str(parse.pk)], retries=0)  # no Retry

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert not parse.infra_failure
    call = LlmUsage.objects.get(outcome="api_error")
    assert (call.error_type, call.cost_usd) == ("SoftTimeLimitExceeded", None)


def test_the_soft_limit_while_reading_the_file_fails_the_parse_and_counts(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch, settings: Any
) -> None:
    claude = claude_steps(monkeypatch, settings, reply(NOTHING_FOUND))
    slow = mock.Mock(side_effect=SoftTimeLimitExceeded())
    monkeypatch.setattr("apps.core.documents._pdf_text", slow)
    parse = queued_cv(recruiter_profile)

    parse_cv.apply(args=[str(parse.pk)])

    parse.refresh_from_db()
    assert (parse.status, parse.error) == (CvParseStatus.FAILED, UNREADABLE)
    assert not parse.infra_failure
    assert claude.calls == []


def test_the_reaper_runs_every_two_minutes_on_the_default_queue(settings: Any) -> None:
    entries = settings.CELERY_BEAT_SCHEDULE.values()
    (entry,) = [e for e in entries if e["task"] == "candidates.reap_stuck_cv_parses"]

    assert entry["schedule"] == crontab(minute="*/2")
    assert entry["task"] not in settings.CELERY_TASK_ROUTES
