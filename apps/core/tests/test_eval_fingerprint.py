"""The check that a prompt or schema cannot change without an evaluation: see evals/README.md.

CI runs it with no API key, and nothing is sent.
"""

import json
from datetime import date
from typing import Any, cast

import anthropic
import pytest
from django.utils import timezone

from apps.candidates import llm_parsing
from apps.core import documents
from apps.jobs import jd_parsing
from evals.fingerprint import fingerprint, request_shape
from evals.record import RECORDED

PARSING = {"cv": llm_parsing, "jd": jd_parsing}
FEATURES = sorted(PARSING)


def test_the_fingerprint_ignores_todays_date(monkeypatch: pytest.MonkeyPatch) -> None:
    seen = set()
    for today in (date(2026, 1, 2), date(2027, 11, 30)):
        monkeypatch.setattr(timezone, "localdate", lambda today=today: today)
        assert "Today is <date>." in request_shape("cv")["system"]
        seen.add(fingerprint("cv"))

    assert len(seen) == 1


@pytest.mark.parametrize("feature", FEATURES)
def test_the_fingerprint_changes_with_the_prompt(
    monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    before = fingerprint(feature)
    prompt = PARSING[feature].instructions()
    monkeypatch.setattr(PARSING[feature], "instructions", lambda: f"{prompt} Be brief.")

    assert fingerprint(feature) != before


@pytest.mark.parametrize("feature", FEATURES)
def test_the_fingerprint_changes_with_the_order_of_the_schema_keys(
    monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    before, schema = fingerprint(feature), request_shape(feature)["output_config"]["format"]
    transform = anthropic.transform_schema

    def reordered(source: Any) -> dict[str, Any]:
        out = transform(source)
        return {**out, "properties": dict(reversed(out["properties"].items()))}

    monkeypatch.setattr(documents.anthropic, "transform_schema", reordered)

    assert request_shape(feature)["output_config"]["format"] == schema  # the same but for order
    assert fingerprint(feature) != before


@pytest.mark.parametrize("feature", FEATURES)
def test_fingerprinting_builds_no_client(monkeypatch: pytest.MonkeyPatch, feature: str) -> None:
    def refuse(**_: Any) -> None:
        raise AssertionError("a client was built")

    monkeypatch.setattr(anthropic, "Anthropic", refuse)

    shape = request_shape(feature)

    request = {"max_tokens", "messages", "output_config", "system"}
    assert set(shape) == request | {"pdf", "MAX_PDF_PAGES", "MAX_SOURCE_CHARS"}
    assert "DOCUMENT" in shape["messages"][0]["content"][0]["text"]
    assert set(shape["pdf"]) == request
    assert shape["pdf"]["messages"][0]["content"] == [
        {
            "type": "document",
            "source": {"type": "base64", "media_type": "application/pdf", "data": "<file>"},
        }
    ]
    assert len(fingerprint(feature)) == 16


@pytest.mark.parametrize("feature", FEATURES)
def test_the_fingerprint_changes_with_how_a_pdf_is_sent(
    monkeypatch: pytest.MonkeyPatch, feature: str
) -> None:
    before, text_request = fingerprint(feature), request_shape(feature)["messages"]
    build = documents.source_block

    def cached(data: bytes, filename: str, text: str, tag: str) -> Any:
        block = build(data, filename, text, tag)
        if not filename.endswith(".pdf"):
            return block
        return {**cast("dict[str, Any]", block), "cache_control": {"type": "ephemeral"}}

    monkeypatch.setattr(PARSING[feature], "source_block", cached)

    assert request_shape(feature)["messages"] == text_request  # a text document is as it was
    assert fingerprint(feature) != before


@pytest.mark.parametrize("feature", FEATURES)
def test_prompt_and_schema_match_the_recorded_eval(feature: str) -> None:
    recorded = json.loads(RECORDED.read_text(encoding="utf-8"))

    assert fingerprint(feature) == recorded[feature]["fingerprint"], (
        f"{feature} prompt or schema changed: get the owner's approval, run the smoke set "
        f"(evals/README.md), then `uv run python -m evals.record {feature} "
        "--evaluated-on <date> --note <text>`"
    )
