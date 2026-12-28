"""The OpenAPI schema documents the error responses, so the typed client knows their body."""

from collections.abc import Iterator
from typing import Any

import pytest
from drf_spectacular.generators import SchemaGenerator

from apps.core.errors import ERROR_CODES, ERROR_PARAMS
from apps.core.schema import add_error_responses

NO_4XX_PATHS = {"/api/v1/health", "/api/v1/csrf"}
INVITE_OPERATIONS = {
    "company_members_create",
    "company_member_resend_invite_create",
    "ops_companies_create",
    "ops_company_members_create",
    "ops_company_members_resend_invite_create",
    "ops_recruiters_create",
}
PARAMS = {
    "type": "object",
    "additionalProperties": {"oneOf": [{"type": "string"}, {"type": "number"}]},
}
ERROR_RESPONSE = {
    "description": "Error",
    "content": {"application/json": {"schema": {"$ref": "#/components/schemas/ErrorBody"}}},
}


@pytest.fixture(scope="module")
def schema() -> dict[str, Any]:
    document: dict[str, Any] = SchemaGenerator().get_schema(request=None, public=True)
    return document


def _operations(schema: dict[str, Any]) -> Iterator[tuple[str, dict[str, Any]]]:
    for path, operations in schema["paths"].items():
        for operation in operations.values():
            yield path, operation


def _documenting(schema: dict[str, Any], status: str) -> set[str]:
    """The operation ids that answer `status`, each one with the error body."""
    found = set()
    for _, operation in _operations(schema):
        if status in operation["responses"]:
            assert operation["responses"][status] == ERROR_RESPONSE
            found.add(operation["operationId"])
    return found


def test_every_operation_but_health_and_csrf_documents_4xx(schema: dict[str, Any]) -> None:
    assert set(schema["paths"]) >= NO_4XX_PATHS
    expected = {op["operationId"] for path, op in _operations(schema) if path not in NO_4XX_PATHS}

    assert _documenting(schema, "4XX") == expected


def test_only_the_invite_operations_document_502(schema: dict[str, Any]) -> None:
    assert _documenting(schema, "502") == INVITE_OPERATIONS


def test_only_jd_parsing_documents_503(schema: dict[str, Any]) -> None:
    assert _documenting(schema, "503") == {"jd_parses_create"}


def test_the_error_body_has_the_shape_of_the_exception_handler(schema: dict[str, Any]) -> None:
    body = schema["components"]["schemas"]["ErrorBody"]
    item = schema["components"]["schemas"]["ErrorItem"]

    assert body["required"] == ["detail", "code"]
    assert body["properties"]["fields"]["additionalProperties"] == {
        "type": "array",
        "items": {"$ref": "#/components/schemas/ErrorItem"},
    }
    assert item["required"] == ["detail", "code"]
    assert item["properties"] == {
        "detail": {"type": "string"},
        "code": {"type": "string"},
        "params": PARAMS,
    }
    assert body["properties"]["params"] == PARAMS


def test_the_codes_are_listed_without_closing_the_string(schema: dict[str, Any]) -> None:
    code = schema["components"]["schemas"]["ErrorBody"]["properties"]["code"]

    # Not an `enum`: DRF's own codes (`empty`, `max_digits`, ...) reach clients too.
    assert code == {
        "type": "string",
        "x-error-codes": sorted(ERROR_CODES),
        "x-error-params": {name: sorted(params) for name, params in ERROR_PARAMS.items()},
    }
    assert ERROR_PARAMS.keys() <= ERROR_CODES


@pytest.mark.parametrize("name", ["ErrorBody", "ErrorItem"])
def test_a_component_with_the_name_of_an_error_schema_is_refused(name: str) -> None:
    result = {"paths": {}, "components": {"schemas": {name: {"type": "object"}}}}

    with pytest.raises(ValueError, match=name):
        add_error_responses(result, generator=None, request=None, public=True)


def test_a_response_a_view_declared_is_kept() -> None:
    declared = {"description": "Declared by the view"}
    result = {
        "paths": {
            "/api/v1/jd-parses": {
                "post": {"operationId": "jd_parses_create", "responses": {"503": declared}}
            }
        }
    }

    add_error_responses(result, generator=None, request=None, public=True)

    responses = result["paths"]["/api/v1/jd-parses"]["post"]["responses"]
    assert responses == {"503": declared, "4XX": ERROR_RESPONSE}
