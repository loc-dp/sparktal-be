"""The values of an error message (`params`), so the frontend can say them in its own language."""

from collections.abc import Callable
from decimal import Decimal
from typing import Any, cast

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import override_settings
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail, PermissionDenied, Throttled, ValidationError
from rest_framework.response import Response
from rest_framework.test import APIClient
from rest_framework.throttling import ScopedRateThrottle

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.models import Company
from apps.core.errors import with_params
from apps.core.exceptions import api_exception_handler
from apps.exports.constants import RATE_LIMIT_MAX, RATE_LIMIT_WINDOW
from apps.exports.throttle import consume_export_quota
from apps.jobs.models import Job
from apps.jobs.tests.conftest import TeamWorld, team_world  # noqa: F401
from apps.recruiters.models import RecruiterProfile

ClientFor = Callable[[User], APIClient]


def handle(exc: Exception) -> Response:
    response = api_exception_handler(exc, {})
    assert response is not None
    return response


def refused(response: Any, name: str) -> dict[str, Any]:
    """The first error of a field, once the summary is seen to repeat it."""
    assert response.status_code == 400, response.content
    body = response.json()
    entry: dict[str, Any] = body["fields"][name][0]
    assert {key: body[key] for key in ("detail", "code", "params") if key in body} == entry
    return entry


# `with_params`


def test_with_params_is_the_code_and_carries_the_values() -> None:
    code = with_params("only_approver", name="An")

    assert code == "only_approver"
    assert code.params == {"name": "An"}


def test_with_params_refuses_what_the_contract_does_not_name() -> None:
    with pytest.raises(ValueError, match="Unknown error code"):
        with_params("no_such_code", name="An")
    with pytest.raises(ValueError, match="only_approver"):
        with_params("only_approver", team="Payments")
    with pytest.raises(ValueError, match="file_too_large"):
        with_params("file_too_large", size=3.1)
    with pytest.raises(ValueError, match="not_found"):
        with_params("not_found", name="An")


# The handler


def test_the_values_stay_beside_an_unchanged_detail_and_code() -> None:
    body = handle(PermissionDenied("Only An.", code=with_params("only_approver", name="An"))).data

    assert body == {"detail": "Only An.", "code": "only_approver", "params": {"name": "An"}}
    assert type(body["code"]) is str


def test_a_body_without_values_has_no_params() -> None:
    assert "params" not in handle(PermissionDenied("No.")).data
    body = handle(ValidationError({"name": ["No."]})).data
    assert "params" not in body
    assert "params" not in body["fields"]["name"][0]


@pytest.mark.parametrize(("wait", "minutes"), [(0, 1), (1, 1), (60, 1), (61, 2), (3600, 60)])
def test_the_wait_is_rounded_up_to_minutes(wait: int, minutes: int) -> None:
    assert handle(Throttled(wait=wait)).data["params"] == {"minutes": minutes}


def test_only_a_code_with_minutes_gets_the_wait() -> None:
    assert "params" not in handle(Throttled(wait=90, code="cv_parse_quota")).data


def test_a_replaced_code_drops_the_values_of_the_first_one() -> None:
    exc = PermissionDenied()
    exc.detail = {
        "detail": ErrorDetail("Only An.", with_params("only_approver", name="An")),
        "code": "error",  # type: ignore[dict-item]
    }
    assert handle(exc).data == {"detail": "Only An.", "code": "error"}


def test_an_unknown_wait_gives_no_params() -> None:
    assert "params" not in handle(Throttled()).data


# The limits, read from DRF's sentences: an upgrade that rewords one fails here.


class Limited(serializers.Serializer[Any]):
    longest = serializers.CharField(max_length=3, required=False)
    shortest = serializers.CharField(min_length=1200, required=False)
    top = serializers.IntegerField(max_value=60, required=False)
    bottom = serializers.IntegerField(min_value=-5, required=False)
    price = serializers.DecimalField(
        max_digits=9, decimal_places=2, max_value=Decimal("99.50"), required=False
    )
    floor = serializers.DecimalField(
        max_digits=9, decimal_places=2, min_value=Decimal("0.5"), required=False
    )
    ratio = serializers.FloatField(max_value=1.5, required=False)
    few = serializers.ListField(max_length=1, required=False)
    many = serializers.ListField(min_length=2, required=False)
    words = serializers.ListField(child=serializers.CharField(max_length=2), required=False)
    own = serializers.CharField(
        max_length=3, required=False, error_messages={"max_length": "At most {max_length}."}
    )


@pytest.mark.parametrize(
    ("data", "name", "code", "params"),
    [
        ({"longest": "abcd"}, "longest", "max_length", {"limit": 3}),
        ({"shortest": "a"}, "shortest", "min_length", {"limit": 1200}),
        ({"top": 61}, "top", "max_value", {"limit": 60}),
        ({"bottom": -6}, "bottom", "min_value", {"limit": -5}),
        ({"price": "100"}, "price", "max_value", {"limit": 99.5}),
        ({"floor": "0.1"}, "floor", "min_value", {"limit": 0.5}),
        ({"ratio": 2}, "ratio", "max_value", {"limit": 1.5}),
        ({"words": ["abc"]}, "words.0", "max_length", {"limit": 2}),
        # A number of elements, and a sentence of our own, say nothing about characters.
        ({"few": [1, 2]}, "few", "max_length", None),
        ({"many": [1]}, "many", "min_length", None),
        ({"own": "abcd"}, "own", "max_length", None),
    ],
)
def test_a_limit_comes_from_the_field(
    data: dict[str, Any], name: str, code: str, params: dict[str, Any] | None
) -> None:
    form = Limited(data=data)
    with pytest.raises(ValidationError) as caught:
        form.is_valid(raise_exception=True)

    entry = handle(caught.value).data["fields"][name][0]

    assert entry["code"] == code
    assert entry.get("params") == params
    if params and isinstance(params["limit"], int):
        assert type(entry["params"]["limit"]) is int


# Through the real views


def test_a_throttled_request(
    client_for: ClientFor, company_admin: User, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ScopedRateThrottle, "THROTTLE_RATES", {"member_invite": "1/hour"})
    client = client_for(company_admin)
    client.post("/api/v1/company/members", {}, format="json")

    response = client.post("/api/v1/company/members", {}, format="json")

    assert response.status_code == 429
    body, wait = response.json(), int(response["Retry-After"])
    assert body == {
        "detail": f"Request was throttled. Expected available in {wait} seconds.",
        "code": "throttled",
        "params": {"minutes": 60},
    }


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
def test_too_many_exports(client_for: ClientFor, company_ta: User, job: Job) -> None:
    ApplicationFactory(job=job)
    for _ in range(RATE_LIMIT_MAX):
        consume_export_quota(company_ta)

    response = client_for(company_ta).post(f"/api/v1/jobs/{job.id}/cv-exports", {}, format="json")

    assert response.status_code == 429
    assert response["Retry-After"] == str(RATE_LIMIT_WINDOW)
    body = response.json()
    assert (body["code"], body["params"]) == (
        "export_rate_limited",
        {"minutes": RATE_LIMIT_WINDOW // 60},
    )
    assert body["detail"].endswith(f"Expected available in {RATE_LIMIT_WINDOW} seconds.")


def test_a_text_that_is_too_long(recruiter_client: APIClient) -> None:
    response = recruiter_client.post("/api/v1/candidates", {"full_name": "a" * 121}, format="json")

    assert refused(response, "full_name") == {
        "detail": "Ensure this field has no more than 120 characters.",
        "code": "max_length",
        "params": {"limit": 120},
    }


@pytest.mark.parametrize(
    ("days", "detail", "code", "limit"),
    [
        (366, "Ensure this value is less than or equal to 365.", "max_value", 365),
        (0, "Ensure this value is greater than or equal to 1.", "min_value", 1),
    ],
)
def test_a_number_out_of_range(
    client_for: ClientFor, job: Job, days: int, detail: str, code: str, limit: int
) -> None:
    staff = client_for(cast(User, UserFactory(kind=UserKind.STAFF, is_staff=True)))

    response = staff.put(
        f"/api/v1/ops/jobs/{job.pk}/bounty",
        {"bounty_type": "pct", "bounty_pct": 20, "guarantee_days": days},
        format="json",
    )

    assert refused(response, "guarantee_days") == {
        "detail": detail,
        "code": code,
        "params": {"limit": limit},
    }


@pytest.mark.parametrize("kind", ["PDF", "DOCX", "DOC"])
def test_a_cv_that_is_not_what_its_name_says(
    recruiter_client: APIClient, recruiter_profile: RecruiterProfile, kind: str
) -> None:
    candidate = CandidateFactory(owner=recruiter_profile)
    upload = SimpleUploadedFile(f"cv.{kind.lower()}", b"plain text")

    response = recruiter_client.put(
        f"/api/v1/candidates/{candidate.pk}/cv", {"file": upload}, format="multipart"
    )

    assert refused(response, "file") == {
        "detail": f"This file does not look like a real {kind}.",
        "code": "file_content_mismatch",
        "params": {"type": kind},
    }


@pytest.mark.parametrize(("extra", "size"), [(1, 2.1), (int(1.14 * 1024 * 1024), 3.2)])
def test_a_logo_that_is_too_large(
    client_for: ClientFor, company_admin: User, extra: int, size: float
) -> None:
    content = b"x" * (2 * 1024 * 1024 + extra)
    big = SimpleUploadedFile("logo.png", content, content_type="image/png")

    response = client_for(company_admin).put(
        "/api/v1/company/logo", {"file": big}, format="multipart"
    )

    assert refused(response, "file") == {
        "detail": f"This file is {size} MB. The limit is 2 MB.",
        "code": "file_too_large",
        "params": {"size": size, "limit": 2},
    }


def test_a_logo_that_is_no_image(client_for: ClientFor, company_admin: User) -> None:
    svg = SimpleUploadedFile("logo.svg", b"<svg/>", content_type="image/svg+xml")

    response = client_for(company_admin).put(
        "/api/v1/company/logo", {"file": svg}, format="multipart"
    )

    assert refused(response, "file") == {
        "detail": "“logo.svg” isn't a supported image. Use PNG, JPG or WebP.",
        "code": "unsupported_image",
        "params": {"name": "logo.svg"},
    }


def test_a_year_out_of_range(client_for: ClientFor, company_admin: User) -> None:
    year = timezone.localdate().year

    response = client_for(company_admin).patch(
        "/api/v1/company", {"year_incorporated": year + 5}, format="json"
    )

    assert refused(response, "year_incorporated") == {
        "detail": f"Enter a year between 1900 and {year}.",
        "code": "year_out_of_range",
        "params": {"max": year},
    }


def test_an_about_text_that_is_too_short(
    client_for: ClientFor, company_admin: User, company: Company
) -> None:
    company.about = "Too short."
    company.save()

    response = client_for(company_admin).post("/api/v1/company/complete")

    assert refused(response, "about") == {
        "detail": "Write at least 100 characters so recruiters can pitch your company (90 to go).",
        "code": "about_too_short",
        "params": {"remaining": 90},
    }


def test_a_decision_that_is_someone_elses(
    client_for: ClientFor, company_admin: User, company_ta: User, job: Job
) -> None:
    application = ApplicationFactory(job=job, stage=Stage.NEW)
    client = client_for(company_ta)
    asked = client.post(
        f"/api/v1/applications/{application.pk}/approval-requests",
        {"approver_id": str(company_admin.pk), "note": ""},
        format="json",
    )
    approval = asked.json()["pending_approval"]["id"]

    response = client.post(
        f"/api/v1/approval-requests/{approval}/decision", {"approve": True}, format="json"
    )

    assert response.status_code == 403
    assert response.json() == {
        "detail": f"Only {company_admin.full_name} can decide on this request.",
        "code": "only_approver",
        "params": {"name": company_admin.full_name},
    }


def test_each_team_without_a_viewer_is_named(
    client_for: ClientFor,
    team_world: TeamWorld,  # noqa: F811
) -> None:
    w = team_world

    response = client_for(w.admin).post(
        "/api/v1/jobs",
        {"title": "Lead", "teams": [str(w.team_a.pk), str(w.team_b.pk)], "viewers": []},
        format="json",
    )

    growth, payments = (
        {
            "detail": f"Pick at least one person in {team}, or remove that team.",
            "code": "team_without_viewer",
            "params": {"team": team},
        }
        for team in ("Growth", "Payments")
    )
    assert refused(response, "viewers") == growth
    assert response.json()["fields"]["viewers"] == [growth, payments]
    assert response.json()["viewers"] == [growth["detail"], payments["detail"]]  # the old key
