from collections.abc import Callable
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, cast
from unittest.mock import Mock
from uuid import uuid4
from zoneinfo import ZoneInfo

import anthropic
import pytest
from celery.exceptions import SoftTimeLimitExceeded
from celery.schedules import crontab
from django.contrib import admin
from django.core.files.base import ContentFile
from django.db import connection
from django.test import Client, RequestFactory
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone
from kombu.exceptions import OperationalError

from apps.accounts.models import User
from apps.candidates import llm_parsing
from apps.candidates.models import CvParse, CvParseReader, CvParseStatus
from apps.candidates.tasks import parse_cv
from apps.candidates.tests.factories import CvParseFactory
from apps.companies.models import Company
from apps.companies.tests.factories import CompanyFactory
from apps.core import llm_usage
from apps.core import tasks as core_tasks
from apps.core.documents import ClaudeRead
from apps.core.models import LlmFeature, LlmTenantKind, LlmUsage
from apps.core.testing.claude import REQUEST, FakeClaude, api_error, reply
from apps.core.testing.pdf import make_pdf
from apps.jobs import jd_parsing
from apps.jobs.models import JdParse, JdParseStatus
from apps.jobs.tasks import parse_jd
from apps.jobs.tests.factories import JdParseFactory
from apps.jobs.tests.test_jd_parsing import parsed
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory
from config.celery import app

pytestmark = pytest.mark.django_db

MODEL = "claude-haiku-5-5"
# Long enough not to count as a scan, so the rules can read it when Claude cannot.
CV = """Truong My Hanh
Payments Backend Lead
Email: myhanh.truong@gmail.com
Phone: 0909 172 846
Summary
9 years of experience building payment systems.
Skills
Go, Kafka, PostgreSQL
"""
JD = "Senior Accountant\nResponsibilities\n- Close the books monthly"
CV_REPLY: dict[str, Any] = {
    "is_cv": True,
    "full_name": "Truong My Hanh",
    "jobs": [],
    "current_title": "Payments Backend Lead",
    "email": "myhanh.truong@gmail.com",
    "phone": None,
    "dob": None,
    "location": None,
    "is_expat": None,
    "languages": [],
    "skills": ["Go"],
    "years_experience": None,
    "current_salary": None,
    "expected_salary": None,
}


@pytest.fixture
def claude(monkeypatch: pytest.MonkeyPatch, settings: Any) -> Callable[..., FakeClaude]:
    """Turn both parsers on, answered by a fake that takes the given steps in turn."""
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.CV_PARSE_MODEL = settings.JD_PARSE_MODEL = MODEL

    def answer(*steps: Any) -> FakeClaude:
        fake = FakeClaude(*steps)
        monkeypatch.setattr(llm_parsing, "_client", lambda: fake)
        monkeypatch.setattr(jd_parsing, "_client", lambda: fake)
        return fake

    return answer


def cv_parse(owner: RecruiterProfile, text: str = CV, attempts: int = 0) -> CvParse:
    file = ContentFile(make_pdf(text), name="cv.pdf")
    return cast(CvParse, CvParseFactory(owner=owner, file=file, attempts=attempts))


def jd_parse(company: Company) -> JdParse:
    file = ContentFile(make_pdf(JD), name="jd.pdf")
    return cast(JdParse, JdParseFactory(company=company, file=file))


def test_cost_uses_the_settings_prices(caplog: pytest.LogCaptureFixture) -> None:
    million = 1_000_000
    for model in ("claude-sonnet-5-5", "claude-sonnet-5-5-20261001"):
        cost = llm_usage.estimate_cost_usd(model, input_tokens=million, output_tokens=million)
        assert cost == Decimal("12.000000")
    cached = llm_usage.estimate_cost_usd(
        "claude-sonnet-5-5",
        input_tokens=0,
        output_tokens=0,
        cache_creation_input_tokens=million,
        cache_read_input_tokens=million,
    )
    assert cached == Decimal("2.600000")
    assert llm_usage.estimate_cost_usd("claude-new-1", input_tokens=1, output_tokens=1) is None
    assert "claude-new-1" in caplog.text


@pytest.mark.parametrize(
    ("tokens", "cost"),
    [
        # Up to 100,000 prompt tokens: 0.10 in, 0.50 out, 0.125 cache write, 0.01 cache read.
        ({"input_tokens": 100_000}, "0.010500"),
        # One more, and the whole request pays 0.50, 2.50, 0.625 and 0.05.
        ({"input_tokens": 100_001}, "0.052500"),
        # The prompt is every input token, cached ones included.
        (
            {
                "input_tokens": 20_000,
                "cache_creation_input_tokens": 40_000,
                "cache_read_input_tokens": 40_000,
            },
            "0.007900",
        ),
        (
            {
                "input_tokens": 20_000,
                "cache_creation_input_tokens": 40_000,
                "cache_read_input_tokens": 60_000,
            },
            "0.040500",
        ),
    ],
    ids=["at", "over", "at-with-cache", "over-with-cache"],
)
def test_haiku_costs_more_for_a_long_prompt(tokens: dict[str, int], cost: str) -> None:
    assert llm_usage.estimate_cost_usd(MODEL, output_tokens=1_000, **tokens) == Decimal(cost)


def test_the_longest_model_prefix_wins(settings: Any) -> None:
    def price(usd: str) -> dict[str, str]:
        return {"input": usd, "output": "0", "cache_write": "0", "cache_read": "0"}

    settings.LLM_PRICES_USD_PER_MTOK = {"claude-x": price("1"), "claude-x-5": price("2")}

    cost = llm_usage.estimate_cost_usd("claude-x-5-20270101", input_tokens=1000, output_tokens=0)

    assert cost == Decimal("0.002000")


def test_usage_rows_hold_no_content(
    recruiter_profile: RecruiterProfile,
    claude: Callable[..., FakeClaude],
    caplog: pytest.LogCaptureFixture,
) -> None:
    assert {field.name for field in LlmUsage._meta.get_fields()} == {
        "id",
        "created_at",
        "feature",
        "tenant_kind",
        "tenant_id",
        "parse_id",
        "attempt",
        "model",
        "outcome",
        "stop_reason",
        "status_code",
        "error_type",
        "request_id",
        "latency_ms",
        "input_tokens",
        "output_tokens",
        "cache_creation_input_tokens",
        "cache_read_input_tokens",
        "cost_usd",
    }
    secret = "ZZSENTINEL"
    quoting_error = api_error(400)
    quoting_error.args = (f"Error code: 400 - messages.0: {secret}",)
    claude(
        reply({**CV_REPLY, "full_name": secret, "skills": [secret]}),
        reply(text=f'{{"full_name": "{secret}', stop_reason="max_tokens"),
        reply(text=f'{{"full_name": "{secret}'),
        quoting_error,
    )

    for _ in range(4):
        parse_cv(str(cv_parse(recruiter_profile, f"{CV}{secret}\n").pk))

    rows = list(LlmUsage.objects.values())
    assert len(rows) == 7  # one good call, then three failed calls with their fallbacks
    assert not [value for row in rows for value in row.values() if secret in str(value)]
    assert secret not in caplog.text


def test_a_cv_parse_writes_one_row(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude]
) -> None:
    fake = claude(reply(CV_REPLY, input_tokens=8_000, output_tokens=500))
    parse = cv_parse(recruiter_profile)

    parse_cv(str(parse.pk))
    parse_cv(str(parse.pk))  # delivered twice: the claim stops the second one

    row = LlmUsage.objects.get()
    assert len(fake.calls) == 1
    assert (row.feature, row.tenant_kind) == (LlmFeature.CV_PARSE, LlmTenantKind.RECRUITER)
    assert (row.tenant_id, row.parse_id, row.attempt) == (recruiter_profile.pk, parse.pk, 1)
    assert (row.model, row.outcome, row.stop_reason) == (MODEL, "ok", "end_turn")
    assert (row.request_id, row.status_code, row.error_type) == ("req_test", None, "")
    assert (row.input_tokens, row.output_tokens) == (8_000, 500)
    assert row.cost_usd == Decimal("0.001050")


def test_a_truncated_cv_reply_writes_call_and_fallback_rows(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude]
) -> None:
    claude(reply(stop_reason="max_tokens", input_tokens=8_000, output_tokens=4_000))
    parse = cv_parse(recruiter_profile)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.reader == CvParseReader.RULES
    call, fallback = LlmUsage.objects.order_by("id")
    assert (call.outcome, call.stop_reason, call.request_id) == (
        "truncated",
        "max_tokens",
        "req_test",
    )
    assert (call.input_tokens, call.output_tokens) == (8_000, 4_000)
    assert call.cost_usd == Decimal("0.002800")
    assert (fallback.outcome, fallback.model) == ("fallback", MODEL)
    assert (fallback.tenant_id, fallback.parse_id) == (recruiter_profile.pk, parse.pk)
    assert (fallback.input_tokens, fallback.output_tokens, fallback.cost_usd) == (0, 0, 0)


def test_an_api_error_row_has_status_and_class(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude]
) -> None:
    claude(api_error(529))

    parse_cv.apply(args=[str(cv_parse(recruiter_profile, attempts=2).pk)], retries=2)

    call = LlmUsage.objects.get(outcome="api_error")
    assert (call.status_code, call.error_type, call.model) == (529, "OverloadedError", MODEL)
    assert (call.input_tokens, call.output_tokens, call.cost_usd) == (0, 0, 0)
    assert LlmUsage.objects.filter(outcome="fallback").count() == 1


def without_usage() -> Any:
    message = reply(CV_REPLY)
    del message.usage
    return message


@pytest.mark.parametrize(
    ("step", "outcome"),
    [
        (anthropic.APITimeoutError(request=REQUEST), "api_error"),
        (api_error(None), "api_error"),
        (ValueError("not JSON"), "invalid_output"),
        ("<html></html>", "invalid_output"),
        (without_usage(), "invalid_output"),
    ],
    ids=["timeout", "connection", "not-json", "not-a-message", "no-usage"],
)
def test_a_call_that_may_have_been_billed_has_no_cost(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude], step: Any, outcome: str
) -> None:
    claude(step)

    parse_cv.apply(args=[str(cv_parse(recruiter_profile, attempts=2).pk)], retries=2)

    call, fallback = LlmUsage.objects.order_by("id")
    assert (call.outcome, call.input_tokens, call.output_tokens) == (outcome, 0, 0)
    assert call.cost_usd is None
    assert (fallback.outcome, fallback.cost_usd) == ("fallback", 0)


def test_an_error_status_costs_nothing_even_without_a_price(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude], settings: Any
) -> None:
    claude(api_error(400))
    settings.LLM_PRICES_USD_PER_MTOK = {}

    parse_cv(str(cv_parse(recruiter_profile).pk))

    assert LlmUsage.objects.get(outcome="api_error").cost_usd == 0


def test_a_rejected_document_still_has_its_call_row(
    recruiter_profile: RecruiterProfile, claude: Callable[..., FakeClaude]
) -> None:
    claude(reply({**CV_REPLY, "is_cv": False}))
    parse = cv_parse(recruiter_profile)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert parse.status == CvParseStatus.FAILED
    assert LlmUsage.objects.get().outcome == "ok"  # and no fallback: the rules read nothing


def test_the_rules_alone_write_no_row(recruiter_profile: RecruiterProfile) -> None:
    parse = cv_parse(recruiter_profile)

    parse_cv(str(parse.pk))

    parse.refresh_from_db()
    assert (parse.status, parse.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert not LlmUsage.objects.exists()


def test_a_jd_parse_writes_a_company_row(
    company: Company, claude: Callable[..., FakeClaude]
) -> None:
    claude(reply(parsed().model_dump(), input_tokens=2_400, output_tokens=700))
    parse = jd_parse(company)

    parse_jd(str(parse.pk))

    row = LlmUsage.objects.get()
    assert (row.feature, row.tenant_kind) == (LlmFeature.JD_PARSE, LlmTenantKind.COMPANY)
    assert (row.tenant_id, row.parse_id, row.attempt) == (company.pk, parse.pk, 1)
    assert (row.outcome, row.input_tokens, row.output_tokens) == ("ok", 2_400, 700)
    assert row.cost_usd == Decimal("0.000590")


def test_a_failed_usage_write_does_not_fail_the_parse(
    recruiter_profile: RecruiterProfile,
    company: Company,
    claude: Callable[..., FakeClaude],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    def refuse(**_: Any) -> None:
        raise RuntimeError("database is away")

    monkeypatch.setattr(LlmUsage.objects, "create", refuse)
    claude(reply(CV_REPLY), reply(stop_reason="max_tokens"), reply(parsed().model_dump()))
    good, cut_off = cv_parse(recruiter_profile), cv_parse(recruiter_profile)
    job = jd_parse(company)

    parse_cv(str(good.pk))
    parse_cv(str(cut_off.pk))  # the fallback row is refused too
    parse_jd(str(job.pk))

    for parse in (good, cut_off, job):
        parse.refresh_from_db()
    assert (good.status, good.reader) == (CvParseStatus.DONE, CvParseReader.CLAUDE)
    assert (cut_off.status, cut_off.reader) == (CvParseStatus.DONE, CvParseReader.RULES)
    assert job.status == JdParseStatus.DONE
    assert "Could not record LLM usage" in caplog.text


def test_the_soft_limit_is_not_taken_for_a_failed_write(
    recruiter_profile: RecruiterProfile, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(LlmUsage.objects, "create", Mock(side_effect=SoftTimeLimitExceeded()))
    row: dict[str, Any] = {
        "feature": LlmFeature.CV_PARSE,
        "tenant_kind": LlmTenantKind.RECRUITER,
        "tenant_id": recruiter_profile.pk,
        "parse_id": recruiter_profile.pk,
        "attempt": 1,
    }

    with pytest.raises(SoftTimeLimitExceeded):
        llm_usage.record_call(ClaudeRead(fields=None, model=MODEL), **row)
    with pytest.raises(SoftTimeLimitExceeded):
        llm_usage.record_fallback(model=MODEL, **row)


def test_a_row_the_database_refuses_leaves_the_transaction_usable(
    recruiter_profile: RecruiterProfile,
) -> None:
    llm_usage.record_fallback(
        feature=LlmFeature.CV_PARSE,
        tenant_kind=LlmTenantKind.RECRUITER,
        tenant_id=recruiter_profile.pk,
        parse_id=recruiter_profile.pk,
        attempt=-1,  # the column does not take negative numbers
        model=MODEL,
    )

    assert not LlmUsage.objects.exists()


# --- totals, the daily spend alert and retention ----------------------------------------------

HCM = ZoneInfo("Asia/Ho_Chi_Minh")
NOW = datetime(2026, 12, 29, 10, 0, tzinfo=HCM)


def usage(**values: Any) -> LlmUsage:
    """A stored row, a good CV call unless told otherwise."""
    row: dict[str, Any] = {
        "feature": LlmFeature.CV_PARSE,
        "tenant_kind": LlmTenantKind.RECRUITER,
        "tenant_id": uuid4(),
        "parse_id": uuid4(),
        "model": MODEL,
        "outcome": "ok",
        "cost_usd": Decimal("0.001000"),
    }
    return LlmUsage.objects.create(**{**row, **values})


def made_at(row: LlmUsage, moment: datetime) -> None:
    LlmUsage.objects.filter(pk=row.pk).update(created_at=moment)


@pytest.fixture
def clock(monkeypatch: pytest.MonkeyPatch) -> Callable[[datetime], None]:
    """Stop the clock at NOW; call it to move to another moment."""

    def at(moment: datetime) -> None:
        monkeypatch.setattr(timezone, "now", lambda: moment)

    at(NOW)
    return at


def test_the_totals_keep_fallbacks_apart_and_count_unknown_costs() -> None:
    usage(cost_usd=Decimal("0.001000"))
    usage(outcome="truncated", cost_usd=Decimal("0.002000"))
    usage(outcome="api_error", cost_usd=None)
    usage(outcome="fallback", cost_usd=Decimal(0))

    total = llm_usage.summarise(LlmUsage.objects.all())

    assert (total["calls"], total["failed"], total["fallbacks"]) == (3, 2, 1)
    assert (total["cost_usd"], total["unknown_cost"]) == (Decimal("0.003000"), 1)


def test_the_totals_of_nothing_are_zero_not_none() -> None:
    total = llm_usage.summarise(LlmUsage.objects.all())

    assert total == {
        "calls": 0,
        "failed": 0,
        "fallbacks": 0,
        "cost_usd": 0,
        "unknown_cost": 0,
        "tenants": [],
    }
    assert isinstance(total["cost_usd"], Decimal)


def test_the_totals_name_the_ten_tenants_that_cost_most() -> None:
    tenants = [uuid4() for _ in range(11)]
    for dollars, tenant in enumerate(tenants, start=1):
        usage(tenant_id=tenant, cost_usd=Decimal(dollars))
        usage(tenant_id=tenant, cost_usd=Decimal(0), outcome="fallback")
    unpriced = uuid4()  # no cost known: it sums to nothing, not to the top of the list
    usage(tenant_id=unpriced, tenant_kind=LlmTenantKind.COMPANY, cost_usd=None)
    usage(tenant_id=tenants[-1], cost_usd=Decimal("0.500000"))

    top = llm_usage.summarise(LlmUsage.objects.order_by("-created_at"))["tenants"]

    assert [row["id"] for row in top] == tenants[:0:-1]  # the 10 dearest, dearest first
    assert top[0] == {
        "kind": "recruiter",
        "id": tenants[-1],
        "calls": 2,
        "cost": Decimal("11.500000"),
    }


def test_the_alert_is_sent_once_a_day(
    clock: Callable[[datetime], None], mailoutbox: list[Any], settings: Any
) -> None:
    usage(cost_usd=Decimal("1.500000"))
    usage(cost_usd=Decimal("0.600000"))

    assert core_tasks.alert_llm_spend() is True
    assert core_tasks.alert_llm_spend() is False

    (mail,) = mailoutbox
    assert (mail.to, mail.from_email) == (
        [settings.SPARKTAL_OPS_EMAIL],
        settings.DEFAULT_FROM_EMAIL,
    )
    assert "2026-12-29" in mail.subject
    assert "US$2.10" in mail.body
    assert "Calls: 2." in mail.body
    assert "unknown" not in mail.body
    assert "see Django admin, LLM usage" in mail.body

    clock(NOW + timedelta(days=1))
    usage(cost_usd=Decimal("2.000000"))  # a new day, and exactly the limit
    assert core_tasks.alert_llm_spend() is True
    assert "2026-12-30" in mailoutbox[1].subject


def test_the_alert_says_how_many_costs_are_unknown(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    usage(cost_usd=Decimal(3))
    usage(outcome="api_error", cost_usd=None)

    assert core_tasks.alert_llm_spend() is True

    assert "unknown cost, not in the amount: 1." in mailoutbox[0].body


def test_the_day_starts_at_midnight_in_ho_chi_minh(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    midnight = NOW.replace(hour=0)  # 17:00 the day before in UTC
    made_at(usage(cost_usd=Decimal(50)), midnight - timedelta(seconds=1))

    assert core_tasks.alert_llm_spend() is False

    made_at(usage(cost_usd=Decimal(2)), midnight)
    assert core_tasks.alert_llm_spend() is True
    assert "US$2.00" in mailoutbox[0].body


MIDNIGHT = NOW.replace(hour=0)  # the start of 29 December


@pytest.mark.parametrize("minute", [0, 59])
def test_spend_after_the_last_run_of_a_day_is_reported_after_midnight(
    clock: Callable[[datetime], None], mailoutbox: list[Any], minute: int
) -> None:
    made_at(usage(cost_usd=Decimal("2.500000")), MIDNIGHT - timedelta(minutes=10))
    clock(MIDNIGHT + timedelta(minutes=minute))

    assert core_tasks.alert_llm_spend() is True
    assert core_tasks.alert_llm_spend() is False

    (mail,) = mailoutbox
    assert mail.subject == "Sparktal: Claude spend reached US$2.50 on 2026-12-28"
    assert "US$2.50 on 2026-12-28 (Asia/Ho_Chi_Minh)" in mail.body
    assert "Calls: 1." in mail.body


def test_a_day_already_reported_is_not_reported_again_after_midnight(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    usage(cost_usd=Decimal(3))
    assert core_tasks.alert_llm_spend() is True

    clock(MIDNIGHT + timedelta(days=1))
    usage(cost_usd=Decimal("0.500000"))  # the new day is under the limit

    assert core_tasks.alert_llm_spend() is False
    assert len(mailoutbox) == 1


def test_each_of_the_two_days_has_its_own_mail(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    made_at(usage(cost_usd=Decimal("2.500000")), MIDNIGHT - timedelta(seconds=1))
    made_at(usage(cost_usd=Decimal(3)), MIDNIGHT)
    clock(MIDNIGHT + timedelta(minutes=30))

    assert core_tasks.alert_llm_spend() is True
    assert core_tasks.alert_llm_spend() is False

    assert [mail.subject for mail in mailoutbox] == [
        "Sparktal: Claude spend reached US$2.50 on 2026-12-28",
        "Sparktal: Claude spend reached US$3.00 on 2026-12-29",
    ]


def test_the_day_before_is_left_alone_after_the_first_hour(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    made_at(usage(cost_usd=Decimal(5)), MIDNIGHT - timedelta(minutes=10))
    clock(MIDNIGHT + timedelta(hours=1))

    assert core_tasks.alert_llm_spend() is False
    assert mailoutbox == []


@pytest.mark.parametrize(("limit", "cost"), [(2, "1.999999"), (0, "50")], ids=["below", "disabled"])
def test_no_alert_below_the_limit_or_when_disabled(
    clock: Callable[[datetime], None],
    mailoutbox: list[Any],
    settings: Any,
    limit: int,
    cost: str,
) -> None:
    settings.LLM_DAILY_SPEND_ALERT_USD = Decimal(limit)
    usage(cost_usd=Decimal(cost))

    assert core_tasks.alert_llm_spend() is False
    assert mailoutbox == []


def test_an_empty_ops_address_logs_instead(
    clock: Callable[[datetime], None],
    mailoutbox: list[Any],
    settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    settings.SPARKTAL_OPS_EMAIL = ""
    usage(cost_usd=Decimal(5))

    assert core_tasks.alert_llm_spend() is False
    assert mailoutbox == []
    assert "SPARKTAL_OPS_EMAIL" in caplog.text

    settings.SPARKTAL_OPS_EMAIL = "ops@test.local"  # nothing was marked as sent
    assert core_tasks.alert_llm_spend() is True


def test_an_alert_that_cannot_be_queued_is_tried_again(
    clock: Callable[[datetime], None], mailoutbox: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    usage(cost_usd=Decimal(5))

    with monkeypatch.context() as broker_away:
        refuse = Mock(side_effect=OperationalError("the broker is away"))
        broker_away.setattr(core_tasks.send_email_task, "delay", refuse)
        with pytest.raises(OperationalError):
            core_tasks.alert_llm_spend()

    assert core_tasks.alert_llm_spend() is True
    assert len(mailoutbox) == 1


def failed_calls(*statuses: int | None) -> None:
    for status in statuses:
        usage(outcome="api_error", status_code=status, cost_usd=None if status is None else 0)


@pytest.mark.parametrize("status", [401, 402, 403, 404])
def test_one_call_refused_for_the_account_or_the_model_mails_ops(
    clock: Callable[[datetime], None], mailoutbox: list[Any], settings: Any, status: int
) -> None:
    settings.LLM_DAILY_SPEND_ALERT_USD = Decimal(0)  # the spend alert is off, this one is not
    for _ in range(9):
        usage()
    failed_calls(status)

    assert core_tasks.alert_llm_spend() is True
    assert core_tasks.alert_llm_spend() is False

    (mail,) = mailoutbox
    assert (mail.to, mail.from_email) == (
        [settings.SPARKTAL_OPS_EMAIL],
        settings.DEFAULT_FROM_EMAIL,
    )
    assert mail.subject == "Sparktal: Claude refuses our calls on 2026-12-29"
    assert "1 of 10 calls to Claude failed in the last hour." in mail.body
    assert f"Status {status}: 1." in mail.body
    assert "the API key, the billing or the model name is wrong" in mail.body
    assert "see Django admin, LLM usage" in mail.body


def test_an_outage_mails_ops_with_the_counts_by_status(
    clock: Callable[[datetime], None], mailoutbox: list[Any], company: Company
) -> None:
    failed_calls(529, 529, 529, None)
    usage(
        outcome="api_error",
        status_code=400,
        error_type="BadRequestError",
        tenant_kind=LlmTenantKind.COMPANY,
        tenant_id=company.pk,
    )
    for _ in range(5):
        usage()

    assert core_tasks.alert_llm_spend() is True

    (mail,) = mailoutbox
    assert mail.subject == "Sparktal: Claude calls are failing on 2026-12-29"
    assert mail.body.splitlines() == [
        "5 of 10 calls to Claude failed in the last hour.",
        "Status 400: 1.",
        "Status 529: 3.",
        "No status (a timeout or a lost connection): 1.",
        "For details, see Django admin, LLM usage.",
    ]


def test_a_few_failures_or_a_small_share_of_them_are_no_outage(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    failed_calls(529, 529, None, None)
    for _ in range(6):
        usage(outcome="fallback", cost_usd=Decimal(0))  # not a call, and not a failed one
    assert core_tasks.alert_llm_spend() is False  # all of them failed, but only 4

    failed_calls(500)
    for _ in range(6):
        usage(outcome="truncated")  # Claude answered
    assert core_tasks.alert_llm_spend() is False  # 5 of 11
    assert mailoutbox == []


def test_fallback_rows_do_not_dilute_an_outage(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    failed_calls(529, 529, 529, 529, 529)
    for _ in range(6):
        usage(outcome="fallback", cost_usd=Decimal(0))

    assert core_tasks.alert_llm_spend() is True


def test_only_the_last_hour_counts_as_failing(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    row = usage(outcome="api_error", status_code=401)
    made_at(row, NOW - timedelta(minutes=61))
    assert core_tasks.alert_llm_spend() is False

    made_at(row, NOW - timedelta(minutes=59))
    assert core_tasks.alert_llm_spend() is True

    clock(NOW + timedelta(days=1))
    failed_calls(401)  # still broken the next day
    assert core_tasks.alert_llm_spend() is True
    assert len(mailoutbox) == 2


def test_the_spend_and_the_failure_mail_do_not_hide_each_other(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    usage(cost_usd=Decimal(3))
    assert core_tasks.alert_llm_spend() is True
    failed_calls(401)
    assert core_tasks.alert_llm_spend() is True

    assert [mail.subject for mail in mailoutbox] == [
        "Sparktal: Claude spend reached US$3.00 on 2026-12-29",
        "Sparktal: Claude refuses our calls on 2026-12-29",
    ]


OUTAGE = "Sparktal: Claude calls are failing on 2026-12-29"
REFUSED = "Sparktal: Claude refuses our calls on 2026-12-29"


@pytest.mark.parametrize(
    ("first", "then", "subjects"),
    [
        ([529] * 5, [401], [OUTAGE, REFUSED]),
        ([402], [529] * 5, [REFUSED, OUTAGE]),
    ],
    ids=["outage-first", "refused-first"],
)
def test_an_outage_and_a_dead_key_each_have_their_own_mail(
    clock: Callable[[datetime], None],
    mailoutbox: list[Any],
    first: list[int],
    then: list[int],
    subjects: list[str],
) -> None:
    failed_calls(*first)
    assert core_tasks.alert_llm_spend() is True
    clock(NOW + timedelta(hours=5))
    failed_calls(*then)
    assert core_tasks.alert_llm_spend() is True
    assert core_tasks.alert_llm_spend() is False

    assert [mail.subject for mail in mailoutbox] == subjects


def test_an_outage_and_a_dead_key_seen_together_share_one_mail(
    clock: Callable[[datetime], None], mailoutbox: list[Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    failed_calls(529, 529, 529, 529, 529, 401)

    with monkeypatch.context() as broker_away:
        refuse = Mock(side_effect=OperationalError("the broker is away"))
        broker_away.setattr(core_tasks.send_email_task, "delay", refuse)
        with pytest.raises(OperationalError):
            core_tasks.alert_llm_spend()
    assert core_tasks.alert_llm_spend() is True  # neither was marked as sent

    (mail,) = mailoutbox
    assert mail.subject == REFUSED
    assert "Status 401: 1." in mail.body
    assert "Status 529: 5." in mail.body
    # Each of the two alone finds its day used up.
    for alone in (401, 529):
        LlmUsage.objects.all().delete()
        failed_calls(*[alone] * 5)
        assert core_tasks.alert_llm_spend() is False


def test_a_dead_key_is_mailed_once_however_many_calls_it_fails(
    clock: Callable[[datetime], None], mailoutbox: list[Any]
) -> None:
    failed_calls(401)
    assert core_tasks.alert_llm_spend() is True
    failed_calls(*[401] * 9)
    assert core_tasks.alert_llm_spend() is False

    failed_calls(*[529] * 5)  # a third of all calls, but every one that was not refused
    assert core_tasks.alert_llm_spend() is True


def test_a_failure_alert_that_cannot_be_queued_is_tried_again(
    clock: Callable[[datetime], None],
    mailoutbox: list[Any],
    monkeypatch: pytest.MonkeyPatch,
    settings: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    failed_calls(401)

    with monkeypatch.context() as broker_away:
        refuse = Mock(side_effect=OperationalError("the broker is away"))
        broker_away.setattr(core_tasks.send_email_task, "delay", refuse)
        with pytest.raises(OperationalError):
            core_tasks.alert_llm_spend()

    ops, settings.SPARKTAL_OPS_EMAIL = settings.SPARKTAL_OPS_EMAIL, ""
    assert core_tasks.alert_llm_spend() is False
    assert "SPARKTAL_OPS_EMAIL" in caplog.text

    settings.SPARKTAL_OPS_EMAIL = ops
    assert core_tasks.alert_llm_spend() is True
    assert len(mailoutbox) == 1


def test_purge_keeps_the_retention_window() -> None:
    old, kept = usage(), usage()
    made_at(old, timezone.now() - timedelta(days=401))
    made_at(kept, timezone.now() - timedelta(days=399))

    assert core_tasks.purge_llm_usage() == 1
    assert list(LlmUsage.objects.values_list("pk", flat=True)) == [kept.pk]


def test_a_retention_of_zero_keeps_every_row(settings: Any) -> None:
    settings.LLM_USAGE_RETENTION_DAYS = 0
    made_at(usage(), timezone.now() - timedelta(days=4000))

    assert core_tasks.purge_llm_usage() == 0
    assert LlmUsage.objects.count() == 1


@pytest.mark.parametrize(
    ("task", "schedule"),
    [
        ("core.alert_llm_spend", crontab(minute="*/15")),
        ("core.purge_llm_usage", crontab(hour=3, minute=30)),
    ],
)
def test_beat_runs_the_usage_tasks_on_the_default_queue(
    settings: Any, task: str, schedule: crontab
) -> None:
    (entry,) = [e for e in settings.CELERY_BEAT_SCHEDULE.values() if e["task"] == task]

    assert entry["schedule"] == schedule
    assert app.amqp.router.route({}, task)["queue"].name == "default"
    app.loader.import_default_modules()
    assert task in app.tasks


# --- the admin page ---------------------------------------------------------------------------


def changelist() -> str:
    return reverse("admin:core_llmusage_changelist")


def test_admin_shows_totals_and_is_read_only(
    admin_client: Client, admin_user: User, company: Company, recruiter_profile: RecruiterProfile
) -> None:
    row = usage(tenant_id=recruiter_profile.pk, cost_usd=Decimal("0.001050"))
    usage(
        tenant_id=company.pk,
        tenant_kind=LlmTenantKind.COMPANY,
        feature=LlmFeature.JD_PARSE,
        outcome="api_error",
        cost_usd=None,
    )
    gone = usage(outcome="fallback", cost_usd=Decimal(0))  # its tenant no longer exists

    response = admin_client.get(changelist())

    assert response.status_code == 200
    html = response.content.decode()
    assert "0.001050" in html
    assert "1 row with unknown cost" in html
    for name in ("NorthStar Talent", "Vela Pay", str(gone.tenant_id)):
        assert name in html
    total = response.context["usage_summary"]
    assert (total["calls"], total["failed"], total["fallbacks"]) == (2, 1, 1)

    model_admin = admin.site._registry[LlmUsage]
    request = RequestFactory().get(changelist())
    request.user = admin_user
    assert not model_admin.has_add_permission(request)
    assert not model_admin.has_change_permission(request)
    assert not model_admin.has_delete_permission(request)
    assert admin_client.get(reverse("admin:core_llmusage_add")).status_code == 403
    assert admin_client.get(reverse("admin:core_llmusage_delete", args=[row.pk])).status_code == 403
    change = reverse("admin:core_llmusage_change", args=[row.pk])
    assert admin_client.get(change).status_code == 200  # to read
    assert admin_client.post(change, {"outcome": "ok"}).status_code == 403


def test_the_admin_detail_page_says_when_the_call_happened(admin_client: Client) -> None:
    row = usage()
    made_at(row, NOW)

    response = admin_client.get(reverse("admin:core_llmusage_change", args=[row.pk]))

    html = response.content.decode()
    assert "field-created_at" in html
    assert "2026" in html.split("field-created_at")[1]


def test_the_admin_totals_follow_the_filters_and_the_search(admin_client: Client) -> None:
    wanted = usage(feature=LlmFeature.JD_PARSE, cost_usd=Decimal(3), request_id="req_wanted")
    usage(cost_usd=Decimal(4))

    for query in (
        {"feature__exact": "jd_parse"},
        {"q": "req_wanted"},
        {"q": str(wanted.parse_id)},
        {"q": str(wanted.tenant_id)},
    ):
        response = admin_client.get(changelist(), query)

        total = response.context["usage_summary"]
        assert (total["calls"], total["cost_usd"]) == (1, 3), query

    assert admin_client.get(changelist(), {"nonsense": "1"}).status_code == 302  # no totals


def test_the_admin_escapes_tenant_names(admin_client: Client, company: Company) -> None:
    company.name = "<script>alert(1)</script>"
    company.save(update_fields=["name"])
    usage(tenant_id=company.pk, tenant_kind=LlmTenantKind.COMPANY)

    html = admin_client.get(changelist()).content.decode()

    assert "<script>alert(1)" not in html
    assert html.count("&lt;script&gt;alert(1)&lt;/script&gt;") == 2  # the totals and the list


def test_the_admin_list_reads_each_kind_of_tenant_once(admin_client: Client) -> None:
    def add_tenants(number: int) -> None:
        for n in range(number):
            recruiter = cast(RecruiterProfile, RecruiterProfileFactory())
            usage(tenant_id=recruiter.pk)
            firm = cast(Company, CompanyFactory())
            usage(tenant_id=firm.pk, tenant_kind=LlmTenantKind.COMPANY, cost_usd=Decimal(n))

    def queries() -> list[str]:
        with CaptureQueriesContext(connection) as captured:
            assert admin_client.get(changelist()).status_code == 200
        return [query["sql"] for query in captured]

    add_tenants(1)
    queries()  # the first request of a session also writes the session
    few = queries()
    add_tenants(12)
    many = queries()

    assert len(many) == len(few)
    for table in ("recruiters_recruiterprofile", "companies_company"):
        assert len([sql for sql in many if f'FROM "{table}"' in sql]) == 1
