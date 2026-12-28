"""Error responses of the OpenAPI schema, added in one place instead of on every view.

The body documented here is the one `apps.core.exceptions.api_exception_handler` builds.
"""

from typing import Any

from apps.core.errors import ERROR_CODES, ERROR_PARAMS

# The probe and the CSRF cookie are not calls a client handles errors for.
NO_4XX_PATHS = frozenset({"/api/v1/health", "/api/v1/csrf"})
# These send an invite email before answering, and answer 502 when it does not go out.
INVITE_OPERATIONS = frozenset(
    {
        "company_members_create",
        "company_member_resend_invite_create",
        "ops_companies_create",
        "ops_company_members_create",
        "ops_company_members_resend_invite_create",
        "ops_recruiters_create",
    }
)
# Reading a job description answers 503 while it is switched off.
SWITCHABLE_OPERATIONS = frozenset({"jd_parses_create"})


def add_error_responses(
    result: dict[str, Any], generator: Any, request: Any, public: bool
) -> dict[str, Any]:
    """drf-spectacular postprocessing hook. A response a view already declares is kept."""
    components = result.setdefault("components", {})
    schemas, ours = components.get("schemas", {}), _error_schemas()
    if taken := sorted(schemas.keys() & ours.keys()):
        raise ValueError(f"Rename the serializer behind {taken}: the error contract has that name.")
    components["schemas"] = dict(sorted({**schemas, **ours}.items()))
    for path, operations in result["paths"].items():
        for operation in operations.values():
            statuses = [] if path in NO_4XX_PATHS else ["4XX"]
            if operation["operationId"] in INVITE_OPERATIONS:
                statuses.append("502")
            if operation["operationId"] in SWITCHABLE_OPERATIONS:
                statuses.append("503")
            for status in statuses:
                operation["responses"].setdefault(status, _error_response())
    return result


def _error_response() -> dict[str, Any]:
    body = {"$ref": "#/components/schemas/ErrorBody"}
    return {"description": "Error", "content": {"application/json": {"schema": body}}}


def _error_schemas() -> dict[str, Any]:
    # The values in the message, by name; absent when it has none.
    params = {
        "type": "object",
        "additionalProperties": {"oneOf": [{"type": "string"}, {"type": "number"}]},
    }
    item = {
        "type": "object",
        "properties": {
            "detail": {"type": "string"},
            "code": {"type": "string"},
            "params": params,
        },
        "required": ["detail", "code"],
    }
    # `code` stays a plain string: DRF's own codes (`empty`, `max_digits`, ...) reach clients
    # too, so an `enum` would promise a closed list that is not one.
    code = {
        "type": "string",
        "x-error-codes": sorted(ERROR_CODES),
        "x-error-params": {name: sorted(ERROR_PARAMS[name]) for name in sorted(ERROR_PARAMS)},
    }
    body = {
        "type": "object",
        "properties": {
            "detail": {"type": "string"},
            "code": code,
            "params": params,
            "fields": {
                "type": "object",
                "additionalProperties": {
                    "type": "array",
                    "items": {"$ref": "#/components/schemas/ErrorItem"},
                },
            },
        },
        "required": ["detail", "code"],
    }
    return {"ErrorBody": body, "ErrorItem": item}
