"""One shape for every API error: `{"detail", "code"}`, plus `"fields"` on a validation error,
and `"params"` where the message has values in it (`apps.core.errors.ERROR_PARAMS`).

Only DRF views pass through here. A 500 and allauth's headless endpoints keep their own shape.
"""

import math
import re
from collections.abc import Iterator
from typing import Any

from rest_framework.exceptions import APIException, ErrorDetail, ValidationError
from rest_framework.response import Response
from rest_framework.views import exception_handler

from apps.core.errors import ERROR_PARAMS, code_for

NON_FIELD = "non_field_errors"
# DRF puts these two checks on every `CharField`, under codes of its own that are not in
# `ERROR_CODES`. To a client both are a value that is not valid.
DRF_CODES = {
    "null_characters_not_allowed": "invalid",
    "surrogate_characters_not_allowed": "invalid",
}
# DRF's sentences for the limits of a field. The two lengths also exist for a list, there with
# "elements", and those must not match: the frontend speaks of characters.
LIMIT_SENTENCES = {
    "max_length": re.compile(r"Ensure this field has no more than (\d+) characters\."),
    "min_length": re.compile(r"Ensure this field has at least (\d+) characters\."),
    "max_value": re.compile(r"Ensure this value is less than or equal to (-?\d+(?:\.\d+)?)\."),
    "min_value": re.compile(r"Ensure this value is greater than or equal to (-?\d+(?:\.\d+)?)\."),
}


def api_exception_handler(exc: Exception, context: dict[str, Any]) -> Response | None:
    """DRF's handler, then the error contract on the same response so its headers stay."""
    response = exception_handler(exc, context)
    if response is None:
        return None
    if isinstance(exc, ValidationError):
        response.data = _validation_body(response.data)
    else:
        # Django's `Http404` and `PermissionDenied` are not `APIException`; DRF gives them a detail.
        default = exc if isinstance(exc, APIException) else APIException()
        response.data = _error_body(response.data, default)
    wait = getattr(exc, "wait", None)  # seconds, on `Throttled`; DRF reads it the same way
    if wait is not None and "minutes" in ERROR_PARAMS.get(response.data["code"], ()):
        response.data["params"] = {"minutes": max(1, math.ceil(wait / 60))}
    return response


def _limit(code: str, text: str) -> dict[str, int | float]:
    """The limit in DRF's own sentence: DRF drops the value itself before an error gets here."""
    sentence = LIMIT_SENTENCES.get(code)
    match = sentence.fullmatch(text) if sentence else None
    if match is None:
        return {}
    return {"limit": float(match[1]) if "." in match[1] else int(match[1])}


def _entry(detail: ErrorDetail) -> dict[str, Any]:
    text = str(detail)
    if text.startswith("CSRF Failed"):
        return {"detail": text, "code": "csrf_failed"}
    raised = str(detail.code)
    code = code_for(text) or DRF_CODES.get(raised, raised)
    params = getattr(detail.code, "params", None) or _limit(code, text)
    return {"detail": text, "code": code, **({"params": params} if params else {})}


def _flatten(value: Any, path: str = "") -> Iterator[tuple[str, ErrorDetail]]:
    """Every message of a validation error with its dotted path, e.g. `offices.1.address`."""
    if isinstance(value, dict):
        for key, item in value.items():
            yield from _flatten(item, f"{path}.{key}" if path else str(key))
    elif isinstance(value, list):
        # A list of messages stays on its key; a list of rows (`many=True`) adds the index.
        for index, item in enumerate(value):
            if isinstance(item, dict | list):
                yield from _flatten(item, f"{path}.{index}" if path else str(index))
            else:
                yield from _flatten(item, path)
    else:
        yield path.removesuffix(f".{NON_FIELD}") or NON_FIELD, value


def _validation_body(data: Any) -> dict[str, Any]:
    fields: dict[str, list[dict[str, Any]]] = {}
    for path, detail in _flatten(data):
        fields.setdefault(path, []).append(_entry(detail))
    first = fields.get(NON_FIELD) or next(iter(fields.values()), None)
    summary = first[0] if first else _entry(ErrorDetail("Invalid input.", "invalid"))
    # The old top-level field keys stay until the frontend reads `fields`.
    old = data if isinstance(data, dict) else {}
    return {**old, **summary, "fields": fields}


def _error_body(data: Any, default: APIException) -> dict[str, Any]:
    """The first message of `data`, or the default one of the exception when it holds none."""
    detail = data["detail"] if isinstance(data, dict) and "detail" in data else data
    _, first = next(_flatten(detail), ("", None))
    if first is None:
        first = ErrorDetail(str(default.default_detail), default.default_code)
    body = _entry(first)
    if isinstance(data, dict) and "code" in data and data["code"] != body["code"]:
        body = {"detail": body["detail"], "code": str(data["code"])}
    return body
