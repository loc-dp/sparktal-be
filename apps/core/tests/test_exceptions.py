from typing import Any

import pytest
from django.http import Http404
from rest_framework import serializers
from rest_framework.exceptions import APIException, PermissionDenied, Throttled, ValidationError
from rest_framework.response import Response
from rest_framework.test import APIClient

from apps.core import errors
from apps.core.errors import code_for, coded
from apps.core.exceptions import api_exception_handler
from apps.core.testing.errors import plain_errors
from apps.recruiters.review import ReviewError

REQUIRED = "This field is required."


@pytest.fixture
def registry(monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty registry for one test, so its made-up messages never reach another test."""
    monkeypatch.setattr(errors, "_CODES", {})


def handle(exc: Exception) -> Response:
    response = api_exception_handler(exc, {})
    assert response is not None
    return response


def rejection(serializer: serializers.BaseSerializer[Any]) -> ValidationError:
    with pytest.raises(ValidationError) as caught:
        serializer.is_valid(raise_exception=True)
    return caught.value


def entry(detail: str, code: str) -> dict[str, str]:
    return {"detail": detail, "code": code}


def test_validation_error_keeps_old_keys_and_adds_contract() -> None:
    class Person(serializers.Serializer[Any]):
        name = serializers.CharField()
        age = serializers.IntegerField()

    response = handle(rejection(Person(data={"age": "x"})))

    assert response.status_code == 400
    assert response.data == {
        "name": [REQUIRED],
        "age": ["A valid integer is required."],
        "detail": REQUIRED,
        "code": "required",
        "fields": {
            "name": [entry(REQUIRED, "required")],
            "age": [entry("A valid integer is required.", "invalid")],
        },
    }


def test_new_keys_win_over_fields_with_the_same_name() -> None:
    response = handle(ValidationError({"code": ["Bad promo code."]}))

    assert response.data == {
        "detail": "Bad promo code.",
        "code": "invalid",
        "fields": {"code": [entry("Bad promo code.", "invalid")]},
    }


@pytest.mark.parametrize("value", ["a\x00", "a\ud800"], ids=["null", "surrogate"])
def test_drf_character_checks_answer_with_a_registered_code(value: str) -> None:
    """DRF puts both checks on every `CharField`, with codes of their own."""

    class Term(serializers.Serializer[Any]):
        q = serializers.CharField()

    response = handle(rejection(Term(data={"q": value})))

    assert response.data["code"] == "invalid"
    assert [error["code"] for error in response.data["fields"]["q"]] == ["invalid"]


def test_non_field_errors_lead_the_summary() -> None:
    response = handle(ValidationError({"name": ["Too plain."], "non_field_errors": ["No."]}))

    assert response.data["detail"] == "No."


# DRF 3.18 still answers `many=True` with a list and warns that 3.20 will use a dict.
@pytest.mark.filterwarnings("ignore:The list-based error format")
def test_nested_list_errors_use_dotted_keys() -> None:
    class Office(serializers.Serializer[Any]):
        address = serializers.CharField()

    class Form(serializers.Serializer[Any]):
        offices = Office(many=True)
        recruiter_ids = serializers.ListField(child=serializers.IntegerField())

    data = {"offices": [{"address": "1 Le Loi"}, {}], "recruiter_ids": ["x"]}
    response = handle(rejection(Form(data=data)))

    assert response.data["fields"] == {
        "offices.1.address": [entry(REQUIRED, "required")],
        "recruiter_ids.0": [entry("A valid integer is required.", "invalid")],
    }
    assert (response.data["detail"], response.data["code"]) == (REQUIRED, "required")


@pytest.mark.filterwarnings("ignore:The list-based error format")
def test_nested_non_field_errors_drop_the_suffix() -> None:
    class Band(serializers.Serializer[Any]):
        low = serializers.IntegerField()
        high = serializers.IntegerField()

        def validate(self, attrs: dict[str, Any]) -> dict[str, Any]:
            if attrs["low"] > attrs["high"]:
                raise serializers.ValidationError("Low is above high.")
            return attrs

    class Form(serializers.Serializer[Any]):
        salary = Band()
        bands = Band(many=True)

    wrong = {"low": 2, "high": 1}
    data = {"salary": wrong, "bands": [{"low": 1, "high": 2}, wrong]}
    response = handle(rejection(Form(data=data)))

    assert response.data["fields"] == {
        "salary": [entry("Low is above high.", "invalid")],
        "bands.1": [entry("Low is above high.", "invalid")],
    }


def test_top_level_list_becomes_non_field_errors() -> None:
    response = handle(ValidationError(["First.", "Second."]))

    assert response.data == {
        "detail": "First.",
        "code": "invalid",
        "fields": {"non_field_errors": [entry("First.", "invalid"), entry("Second.", "invalid")]},
    }


def test_empty_validation_error_still_has_a_detail() -> None:
    response = handle(ValidationError([]))

    assert response.data == {"detail": "Invalid input.", "code": "invalid", "fields": {}}


@pytest.mark.usefixtures("registry")
def test_registered_message_gets_its_code() -> None:
    taken = coded("That name is taken.", "nickname_taken")

    class Person(serializers.Serializer[Any]):
        name = serializers.CharField(
            error_messages={"required": coded("Enter the full name", "full_name_required")}
        )

    by_message = handle(PermissionDenied(taken))
    by_error_messages = handle(rejection(Person(data={})))

    assert by_message.data == {"detail": "That name is taken.", "code": "nickname_taken"}
    assert by_error_messages.data["fields"] == {
        "name": [entry("Enter the full name", "full_name_required")]
    }
    assert by_error_messages.data["code"] == "full_name_required"


def test_http404_is_not_found() -> None:
    response = handle(Http404())

    assert response.status_code == 404
    assert response.data == {"detail": "Not found.", "code": "not_found"}


def test_code_already_in_the_data_wins() -> None:
    response = handle(
        ReviewError({"detail": "Already done.", "code": "recruiter_already_approved"})
    )

    assert response.data == {"detail": "Already done.", "code": "recruiter_already_approved"}


def test_list_detail_answers_with_its_first_item() -> None:
    response = handle(APIException(["First.", "Second."]))

    assert response.data == {"detail": "First.", "code": "error"}


@pytest.mark.parametrize(
    ("detail", "expected"),
    [
        ({"stage": ["Moved."], "note": ["Late."]}, entry("Moved.", "stage_conflict")),
        ({"stage": {"to": ["Moved."]}}, entry("Moved.", "stage_conflict")),
        ({"detail": ["Moved."]}, entry("Moved.", "stage_conflict")),
        ([["Moved."], "Late."], entry("Moved.", "stage_conflict")),
        ([], entry("Not now.", "stage_conflict")),
        ([[]], entry("Not now.", "stage_conflict")),
        ({}, entry("Not now.", "stage_conflict")),
    ],
)
def test_an_error_with_an_odd_detail_keeps_its_status(detail: Any, expected: Any) -> None:
    class Refused(APIException):
        status_code = 409
        default_detail = "Not now."
        default_code = "stage_conflict"

    response = handle(Refused(detail))

    assert response.status_code == 409
    assert response.data == expected


@pytest.mark.django_db
def test_csrf_failure_code(user: Any) -> None:
    client = APIClient(enforce_csrf_checks=True)
    client.force_login(user)

    response = client.post("/api/v1/notifications/read", {"all": True}, format="json")

    assert response.status_code == 403
    assert response.json()["code"] == "csrf_failed"
    assert response.json()["detail"].startswith("CSRF Failed")


def test_throttled_keeps_retry_after() -> None:
    response = handle(Throttled(wait=30))

    assert response.status_code == 429
    assert response.headers["Retry-After"] == "30"
    assert response.data["code"] == "throttled"


def test_unhandled_exception_returns_none() -> None:
    assert api_exception_handler(ValueError("boom"), {}) is None


@pytest.mark.django_db
def test_allauth_errors_are_untouched(api_client: APIClient) -> None:
    body = {"email": "nobody@sparktal.com", "password": "wrong-password"}

    response = api_client.post("/_allauth/browser/v1/auth/login", body, format="json")

    assert response.status_code == 400
    assert "errors" in response.json()
    assert "code" not in response.json()


@pytest.mark.usefixtures("registry")
def test_coded_rejects_conflicts() -> None:
    assert coded("One.", "job_rule") == "One."
    assert coded("One.", "job_rule") == "One."

    with pytest.raises(ValueError, match="Unknown error code"):
        coded("Two.", "no_such_code")
    with pytest.raises(ValueError, match="already has the code"):
        coded("One.", "not_yours")
    with pytest.raises(ValueError, match="already has the message"):
        coded("Two.", "job_rule")

    assert code_for("One.") == "job_rule"
    assert code_for("Two.") is None


def test_plain_errors_reads_fields_or_detail() -> None:
    invalid = {"detail": "A.", "code": "invalid", "fields": {"name": [entry("A.", "invalid")]}}

    assert plain_errors(invalid) == {"name": ["A."]}
    assert plain_errors({"detail": "No.", "code": "not_found"}) == {"detail": "No."}
