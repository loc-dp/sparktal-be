"""What a parse sends to Claude, and a short hash of it.

recorded.json holds the hash of the request each feature was last evaluated on, and a test fails
when a prompt, a schema or a size limit moves away from it without a new evaluation. The request is
read from a stand-in client, so nothing is ever sent. Needs Django set up.
"""

import contextlib
import hashlib
import io
import json
import re
from types import SimpleNamespace
from typing import Any
from unittest import mock

from django.test import override_settings
from pypdf import PdfWriter

from apps.candidates import llm_parsing
from apps.core import documents
from apps.jobs import jd_parsing

FEATURES = {"cv": (llm_parsing, "CV_PARSE_MODEL"), "jd": (jd_parsing, "JD_PARSE_MODEL")}
TODAY = re.compile(r"Today is \d{4}-\d{2}-\d{2}")


class _Captured(Exception):
    """The stand-in client raises it: the request has been read, and goes nowhere."""


def _request(feature: str, data: bytes, filename: str, text: str) -> dict[str, Any]:
    """The request a parse makes for one document, without what comes from the environment, the
    calendar or the file: the model, the key, today's date and the file's bytes."""
    parsing, model_setting = FEATURES[feature]
    request: dict[str, Any] = {}

    def create(**kwargs: Any) -> None:
        request.update(kwargs)
        raise _Captured

    client = SimpleNamespace(messages=SimpleNamespace(create=create))
    offline = {"ANTHROPIC_API_KEY": "offline", model_setting: "offline"}
    with (
        mock.patch.object(parsing, "_client", return_value=client),
        override_settings(**offline),
        contextlib.suppress(_Captured),
    ):
        parsing.llm_extract(data, filename, text)
    del request["model"]
    request["system"] = TODAY.sub("Today is <date>", request["system"])
    for block in request["messages"][0]["content"]:
        if "source" in block:
            block["source"]["data"] = "<file>"
    # Every argument, so one added later counts too. In a fixed order: theirs means nothing.
    return dict(sorted(request.items()))


def _one_blank_page() -> bytes:
    writer = PdfWriter()
    writer.add_blank_page(width=72, height=72)
    pdf = io.BytesIO()
    writer.write(pdf)
    return pdf.getvalue()


def request_shape(feature: str) -> dict[str, Any]:
    """What a parse of this feature sends: for a document that goes as text, under "pdf" for one
    that goes as the file, and the limits on how much of either."""
    return {
        **_request(feature, b"", "eval.docx", "DOCUMENT"),
        "pdf": _request(feature, _one_blank_page(), "eval.pdf", ""),
        "MAX_PDF_PAGES": documents.MAX_PDF_PAGES,
        "MAX_SOURCE_CHARS": documents.MAX_SOURCE_CHARS,
    }


def fingerprint(feature: str) -> str:
    # Inner keys keep their order: Claude writes its reply in the order of the schema's.
    body = json.dumps(request_shape(feature), ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
