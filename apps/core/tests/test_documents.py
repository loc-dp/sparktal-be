import base64
import io
import zipfile
from typing import Any
from unittest import mock

import anthropic
import httpx2
import pytest
from anthropic.types import Message, ThinkingBlock
from celery.exceptions import SoftTimeLimitExceeded
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from docx import Document
from pydantic import BaseModel
from pypdf import PdfReader, PdfWriter

from apps.candidates import llm_parsing
from apps.core import documents
from apps.core.attachments import (
    MAX_DOCX_ENTRIES,
    MAX_DOCX_UNCOMPRESSED_BYTES,
    check_docx_archive,
)
from apps.core.documents import (
    DATA_ONLY_GUARD,
    MAX_DOCUMENT_BYTES,
    MAX_PDF_PAGES,
    MAX_SOURCE_CHARS,
    ClaudeRead,
    LlmOutcome,
    extract_text,
    first_pages,
    is_scanned,
    is_truncated,
    read_with_claude,
    source_block,
    validate_document,
)
from apps.core.testing.claude import REQUEST, FakeClaude, api_error, http_client, reply
from apps.core.testing.pdf import make_long_pdf, make_pdf
from apps.jobs import jd_parsing


class Shape(BaseModel):
    title: str | None


def ask(*steps: Message | Exception, **overrides: Any) -> ClaudeRead:
    return read_with_claude(
        FakeClaude(*steps),
        **{
            "model": "claude-haiku-5-5",
            "source": {"type": "text", "text": "<jd>x</jd>"},
            "instructions": "Read it.",
            "output_format": Shape,
            "max_tokens": 100,
            "output_config": {"effort": "low"},
            "label": "JD",
            **overrides,
        },
    )


def test_the_caller_names_the_document_in_type_and_size_errors() -> None:
    with pytest.raises(ValidationError, match="as a JD"):
        validate_document(SimpleUploadedFile("jd.png", b"\x89PNG"), "Upload it as a JD.", "big")
    with pytest.raises(ValidationError, match="JDs must be small"):
        validate_document(
            SimpleUploadedFile("jd.pdf", make_pdf("x") + b"0" * MAX_DOCUMENT_BYTES),
            "type",
            "JDs must be small",
        )


def test_a_pdf_text_layer_is_extracted_and_the_pointer_rewound() -> None:
    upload = SimpleUploadedFile("jd.pdf", make_pdf("Senior Accountant\nHo Chi Minh City"))

    assert "Senior Accountant" in extract_text(upload)
    assert upload.tell() == 0


def test_only_a_pdf_without_text_counts_as_scanned() -> None:
    assert is_scanned("jd.pdf", "")
    assert not is_scanned("jd.docx", "")
    assert not is_scanned("jd.pdf", "x" * 200)


def test_text_is_wrapped_in_the_callers_tag() -> None:
    block = source_block(b"PK", "jd.docx", "Kế toán trưởng", "jd")

    assert block == {"type": "text", "text": "<jd>\nKế toán trưởng\n</jd>"}


def test_a_pdf_goes_as_a_document_without_leading_junk() -> None:
    block = source_block(b"\r\n%PDF-1.4 x", "jd.pdf", "", "jd")

    assert block is not None
    assert block["type"] == "document"
    assert base64.standard_b64decode(block["source"]["data"]) == b"%PDF-1.4 x"  # type: ignore[typeddict-item]


def pages_pdf(count: int) -> bytes:
    """A PDF of `count` pages, page n showing "Page n"."""
    writer = PdfWriter()
    for number in range(1, count + 1):
        writer.append(PdfReader(io.BytesIO(make_pdf(f"Page {number}"))))
    out = io.BytesIO()
    writer.write(out)
    return out.getvalue()


def sent_pdf(block: Any) -> bytes:
    assert block is not None
    assert block["type"] == "document"
    return base64.standard_b64decode(block["source"]["data"])


def test_only_the_first_pages_of_a_long_pdf_are_sent() -> None:
    block = source_block(pages_pdf(MAX_PDF_PAGES + 2), "cv.pdf", "", "cv")

    assert len(PdfReader(io.BytesIO(sent_pdf(block))).pages) == MAX_PDF_PAGES


def test_a_short_pdf_is_sent_untouched() -> None:
    data = pages_pdf(2)
    assert sent_pdf(source_block(data, "cv.pdf", "", "cv")) == data


def test_only_the_first_pages_of_a_long_pdf_are_read() -> None:
    upload = SimpleUploadedFile("cv.pdf", pages_pdf(MAX_PDF_PAGES + 2))

    text = extract_text(upload)

    assert f"Page {MAX_PDF_PAGES}" in text
    assert f"Page {MAX_PDF_PAGES + 1}" not in text


@pytest.mark.parametrize(
    ("data", "filename", "text", "cut"),
    [
        (make_long_pdf("x", MAX_PDF_PAGES + 1), "cv.pdf", "", True),
        (make_long_pdf("x", MAX_PDF_PAGES), "cv.PDF", "", False),
        # Junk before the header is dropped before the page count, as before sending.
        (b"junk\n" + make_long_pdf("x", MAX_PDF_PAGES + 1), "cv.pdf", "", True),
        # A PDF is measured in pages, however much text they hold.
        (make_pdf("x"), "cv.pdf", "a" * (MAX_SOURCE_CHARS + 1), False),
        (b"%PDF-1.4 broken", "cv.pdf", "a" * (MAX_SOURCE_CHARS + 1), False),
        (b"", "cv.docx", "a" * (MAX_SOURCE_CHARS + 1), True),
        (b"", "cv.docx", "a" * MAX_SOURCE_CHARS, False),
    ],
    ids=["11-pages", "10-pages", "junk-first", "long-text-pdf", "broken-pdf", "docx", "docx-fits"],
)
def test_is_truncated(data: bytes, filename: str, text: str, cut: bool) -> None:
    assert is_truncated(data, filename, text) is cut


def test_the_soft_limit_passes_through_the_page_count() -> None:
    out_of_time = mock.patch("pypdf.PdfReader", side_effect=SoftTimeLimitExceeded)

    with out_of_time, pytest.raises(SoftTimeLimitExceeded):
        is_truncated(b"%PDF-1.4", "cv.pdf", "")


def test_long_text_is_cut() -> None:
    block = source_block(b"PK", "cv.docx", "x" * (MAX_SOURCE_CHARS + 500), "cv")

    assert block == {"type": "text", "text": f"<cv>\n{'x' * MAX_SOURCE_CHARS}\n</cv>"}


def test_no_text_and_no_pdf_means_nothing_to_send() -> None:
    assert source_block(b"\xd0\xcf", "jd.doc", "", "jd") is None


# The CV and JD prompts and schemas were evaluated as `messages.parse` sent them, and an
# evaluation costs money: the body must not move by one byte.
@pytest.mark.parametrize(
    ("output_format", "instructions", "max_tokens", "output_config"),
    [
        (Shape, lambda: "Read it.", 100, {"effort": "low"}),
        (
            llm_parsing.ParsedCv,
            llm_parsing.instructions,
            llm_parsing.MAX_OUTPUT_TOKENS,
            llm_parsing.OUTPUT_CONFIG,
        ),
        (
            jd_parsing.ParsedJd,
            jd_parsing.instructions,
            jd_parsing.MAX_OUTPUT_TOKENS,
            jd_parsing.OUTPUT_CONFIG,
        ),
    ],
    ids=["shape", "cv", "jd"],
)
def test_create_sends_the_body_parse_sent(
    output_format: type[BaseModel], instructions: Any, max_tokens: int, output_config: Any
) -> None:
    sent: list[bytes] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        sent.append(request.content)
        message = reply().model_dump(mode="json")
        return httpx2.Response(200, json={**message, "content": []})

    client = anthropic.Anthropic(
        api_key="x",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )
    source: Any = {"type": "text", "text": '<cv>\nKế toán trưởng "A"\n</cv>'}
    prompt = instructions()

    read_with_claude(
        client,
        model="claude-haiku-5-5",
        source=source,
        instructions=prompt,
        output_format=output_format,
        max_tokens=max_tokens,
        output_config=output_config,
        label="CV",
    )
    client.messages.parse(
        model="claude-haiku-5-5",
        max_tokens=max_tokens,
        system=f"{prompt}{DATA_ONLY_GUARD}",
        output_config=output_config,
        messages=[{"role": "user", "content": [source]}],
        output_format=output_format,
    )

    assert len(sent) == 2
    assert sent[0] == sent[1]


def test_a_reply_returns_fields_model_and_tokens() -> None:
    read = ask(reply({"title": "Kế toán trưởng"}, model="claude-haiku-5-5-20261001"))

    assert read.fields == {"title": "Kế toán trưởng"}
    assert read.outcome == LlmOutcome.OK
    assert read.stop_reason == "end_turn"
    assert read.request_id == "req_test"
    assert read.model == "claude-haiku-5-5-20261001"
    assert (read.input_tokens, read.output_tokens) == (900, 120)
    assert (read.cache_creation_input_tokens, read.cache_read_input_tokens) == (0, 0)
    assert (read.status_code, read.error_type, read.retryable) == (None, "", False)


def test_the_cache_token_counts_of_a_reply_are_kept() -> None:
    message = reply({"title": None})
    message.usage.cache_creation_input_tokens = 30
    message.usage.cache_read_input_tokens = 40

    read = ask(message)

    assert (read.cache_creation_input_tokens, read.cache_read_input_tokens) == (30, 40)


def test_the_answer_is_read_from_the_text_after_the_thinking() -> None:
    message = reply({"title": "Kế toán"})
    message.content.insert(0, ThinkingBlock(type="thinking", thinking="", signature="s"))

    assert ask(message).fields == {"title": "Kế toán"}


def test_the_latency_of_a_call_is_measured() -> None:
    with mock.patch("apps.core.documents.time.monotonic", side_effect=[10.0, 10.25]):
        read = ask(reply({"title": None}))

    assert read.latency_ms == 250


@pytest.mark.parametrize("stop_reason", ["max_tokens", "model_context_window_exceeded"])
def test_a_reply_cut_at_max_tokens_is_not_parsed(
    stop_reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    read = ask(reply(text='{"title": "Eng', stop_reason=stop_reason))

    assert read.fields is None
    assert read.outcome == LlmOutcome.TRUNCATED
    assert read.stop_reason == stop_reason
    assert (read.input_tokens, read.output_tokens) == (900, 120)
    assert read.request_id == "req_test"
    assert f"Claude JD parse stopped with {stop_reason} (request req_test)" in caplog.text


def test_refusal_and_bad_json_are_named(caplog: pytest.LogCaptureFixture) -> None:
    assert ask(reply(stop_reason="refusal")).outcome == LlmOutcome.REFUSAL

    read = ask(reply(text="not json: Velapay salary 99"))

    assert read.fields is None
    assert read.outcome == LlmOutcome.INVALID_OUTPUT
    assert read.output_tokens == 120
    assert "Claude JD parse returned unusable output (ValidationError)" in caplog.text
    assert "Velapay" not in caplog.text


def test_a_stop_reason_we_do_not_expect_is_unusable_output() -> None:
    read = ask(reply({"title": "Eng"}, stop_reason="schema_enforcement_failed"))

    assert (read.fields, read.outcome) == (None, LlmOutcome.INVALID_OUTPUT)


def test_a_reply_body_that_is_not_json_is_logged_without_its_content(
    caplog: pytest.LogCaptureFixture,
) -> None:
    read = ask(ValueError("raw reply: Velapay secret salary 99"))

    assert (read.fields, read.outcome) == (None, LlmOutcome.INVALID_OUTPUT)
    assert read.error_type == "ValueError"
    assert "Claude JD parse returned unusable output (ValueError)" in caplog.text
    assert "Velapay" not in caplog.text


def ask_over_http(answer: httpx2.Response | Exception) -> ClaudeRead:
    return read_with_claude(
        http_client(answer),
        model="claude-haiku-5-5",
        source={"type": "text", "text": "<jd>x</jd>"},
        instructions="Read it.",
        output_format=Shape,
        max_tokens=100,
        output_config={"effort": "low"},
        label="JD",
    )


def timeout_caused_by(cause: Exception) -> Exception:
    error = httpx2.ReadTimeout("slow")
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "error",
    [SoftTimeLimitExceeded(), timeout_caused_by(SoftTimeLimitExceeded())],
    ids=["direct", "deeper"],
)
def test_a_call_cut_by_the_soft_limit_is_final(error: Exception) -> None:
    read = ask_over_http(error)

    assert (read.outcome, read.error_type) == (LlmOutcome.API_ERROR, "SoftTimeLimitExceeded")
    assert (read.retryable, read.hit_soft_limit) == (False, True)


def test_a_client_timeout_is_not_the_soft_limit() -> None:
    read = ask_over_http(httpx2.ReadTimeout("slow"))

    assert read.error_type == "APITimeoutError"
    assert (read.retryable, read.hit_soft_limit) == (True, False)


@pytest.mark.parametrize("name", ["cv.pdf", "cv.docx"])
def test_the_soft_limit_passes_through_text_extraction(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    for reader in ("_pdf_text", "_docx_text"):
        monkeypatch.setattr(documents, reader, mock.Mock(side_effect=SoftTimeLimitExceeded()))

    with pytest.raises(SoftTimeLimitExceeded):
        extract_text(SimpleUploadedFile(name, b"x"))


@pytest.mark.parametrize("step", ["pypdf.PdfReader", "pypdf.PdfWriter"])
def test_the_soft_limit_passes_through_the_page_cut(
    step: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = pages_pdf(MAX_PDF_PAGES + 1)
    monkeypatch.setattr(step, mock.Mock(side_effect=SoftTimeLimitExceeded()))

    with pytest.raises(SoftTimeLimitExceeded):
        first_pages(data)


@pytest.mark.parametrize(
    "response",
    [
        httpx2.Response(200, html="<html>Velapay</html>"),
        httpx2.Response(200, json=None, headers={"content-type": "application/json"}),
        httpx2.Response(200, content=b"null", headers={"content-type": "application/json"}),
        httpx2.Response(200, json=["Velapay"]),
        httpx2.Response(200, json={"note": "Velapay"}),
    ],
    ids=["html", "empty", "null", "list", "another-object"],
)
def test_a_200_that_is_not_a_message_is_unusable_output(
    response: httpx2.Response, caplog: pytest.LogCaptureFixture
) -> None:
    read = ask_over_http(response)

    assert (read.fields, read.outcome) == (None, LlmOutcome.INVALID_OUTPUT)
    assert (read.model, read.has_usage, read.retryable) == ("claude-haiku-5-5", False, False)
    assert (read.input_tokens, read.output_tokens) == (0, 0)
    assert "Claude JD parse returned unusable output" in caplog.text
    assert "Velapay" not in caplog.text


@pytest.mark.parametrize(
    "usage",
    ["missing", None, {}, {"input_tokens": 9}],
    ids=["missing", "null", "empty", "half"],
)
def test_a_message_without_usage_is_unusable_output(usage: Any) -> None:
    body = {**reply({"title": "Kế toán"}).model_dump(mode="json"), "usage": usage}
    if usage == "missing":
        del body["usage"]

    read = ask_over_http(httpx2.Response(200, json=body, headers={"request-id": "req_odd"}))

    assert (read.fields, read.outcome) == (None, LlmOutcome.INVALID_OUTPUT)
    assert (read.has_usage, read.retryable, read.request_id) == (False, False, "req_odd")


@pytest.mark.parametrize(
    ("error", "retryable"),
    [
        (anthropic.APITimeoutError(request=REQUEST), True),
        (api_error(None), True),
        *((api_error(status), True) for status in (408, 409, 429, 500, 502, 503, 504, 529)),
        *((api_error(status), False) for status in (400, 401, 402, 403, 404, 413, 422)),
        (api_error(429, {"x-should-retry": "false"}), False),
        (api_error(529, {"x-should-retry": "false"}), False),
    ],
)
def test_api_errors_are_classified(error: anthropic.APIError, retryable: bool) -> None:
    read = ask(error)

    assert read.outcome == LlmOutcome.API_ERROR
    assert read.retryable is retryable
    assert read.error_type == type(error).__name__
    assert read.status_code == getattr(error, "status_code", None)
    assert read.model == "claude-haiku-5-5"
    assert read.fields is None
    assert (read.input_tokens, read.output_tokens, read.has_usage) == (0, 0, False)


@pytest.mark.parametrize(
    ("header", "seconds"),
    [
        ("12", 12.0),
        ("0.5", 0.5),
        ("Wed, 21 Oct 2026 07:28:00 GMT", None),
        ("nan", None),
        ("inf", None),
        ("-3", None),
    ],
)
def test_retry_after_is_read_only_as_a_number_of_seconds(
    header: str, seconds: float | None
) -> None:
    assert ask(api_error(429, {"retry-after": header})).retry_after == seconds


def test_an_api_error_is_logged_by_class_and_request_id_only(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # The API's message can quote the request, which holds the document.
    response = httpx2.Response(400, request=REQUEST, headers={"request-id": "req_bad"})
    error = anthropic.BadRequestError(
        "messages.0: Velapay salary 99", response=response, body={"error": "Velapay"}
    )

    read = ask(error)

    assert read.request_id == "req_bad"
    assert "Claude JD parse failed (BadRequestError, request req_bad)" in caplog.text
    assert "Velapay" not in caplog.text


def docx_upload(build: Any) -> SimpleUploadedFile:
    document = Document()
    build(document)
    buffer = io.BytesIO()
    document.save(buffer)
    return SimpleUploadedFile("jd.docx", buffer.getvalue())


def test_a_docx_reads_in_order_with_its_tables_in_place() -> None:
    # Tables used to come after every paragraph, far from the heading they belong to.
    def build(document: Any) -> None:
        document.add_paragraph("Mô tả công việc")
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Chức danh"
        table.cell(0, 1).text = "Kế toán trưởng"
        document.add_paragraph("Yêu cầu")

    lines = extract_text(docx_upload(build)).splitlines()

    assert lines == ["Mô tả công việc", "Chức danh | Kế toán trưởng", "Yêu cầu"]


def test_a_merged_cell_is_read_once() -> None:
    # A JD form merges its summary across the row; it came back three times.
    def build(document: Any) -> None:
        table = document.add_table(rows=3, cols=3)
        summary = table.cell(0, 0).merge(table.cell(0, 2))
        summary.text = "Tóm lược công việc"
        label = table.cell(1, 0).merge(table.cell(2, 0))
        label.text = "Nhiệm vụ"
        table.cell(1, 1).text = "Lập báo cáo tài chính"
        table.cell(2, 1).text = "Quản lý dòng tiền"

    text = extract_text(docx_upload(build))

    assert text.count("Tóm lược công việc") == 1
    assert text.count("Nhiệm vụ") == 1
    assert "Nhiệm vụ | Lập báo cáo tài chính" in text
    assert "Quản lý dòng tiền" in text


def test_a_short_two_line_label_cell_stays_on_one_line() -> None:
    def build(document: Any) -> None:
        table = document.add_table(rows=1, cols=2)
        table.cell(0, 0).text = "Tên chức danh\nPosition Title"
        table.cell(0, 1).text = "Trưởng phòng QA"

    assert extract_text(docx_upload(build)) == "Tên chức danh / Position Title | Trưởng phòng QA"


def test_list_paragraphs_keep_a_bullet() -> None:
    def build(document: Any) -> None:
        document.add_paragraph("Quyền lợi")
        document.add_paragraph("Thưởng tháng 13", style="List Bullet")
        document.add_paragraph("• Bảo hiểm đầy đủ", style="List Bullet")

    lines = extract_text(docx_upload(build)).splitlines()

    assert lines == ["Quyền lợi", "- Thưởng tháng 13", "• Bảo hiểm đầy đủ"]


def many_entries_docx() -> SimpleUploadedFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("word/document.xml", "<document/>")
        for index in range(MAX_DOCX_ENTRIES):
            archive.writestr(f"x/{index}", "")
    return SimpleUploadedFile("many.docx", buffer.getvalue())


def inflating_docx() -> SimpleUploadedFile:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("word/document.xml", "<document/>")
        with archive.open("padding.bin", "w", force_zip64=True) as entry:
            chunk = b"\0" * (1024 * 1024)
            for _ in range(MAX_DOCX_UNCOMPRESSED_BYTES // len(chunk) + 1):
                entry.write(chunk)
    return SimpleUploadedFile("zipbomb.docx", buffer.getvalue())


def test_a_docx_with_too_many_entries_is_rejected() -> None:
    with pytest.raises(ValidationError, match="real DOCX"):
        validate_document(many_entries_docx(), "Upload it as a JD.", "big")


def test_a_docx_that_inflates_past_the_limit_is_rejected() -> None:
    upload = inflating_docx()
    assert (upload.size or 0) < MAX_DOCUMENT_BYTES
    with pytest.raises(ValidationError, match="real DOCX"):
        validate_document(upload, "Upload it as a JD.", "big")


def test_a_docx_that_is_not_a_zip_is_rejected_by_the_archive_check() -> None:
    with pytest.raises(ValidationError, match="not a zip"):
        check_docx_archive(SimpleUploadedFile("a.docx", b"PK\x03\x04 junk"), "not a zip")


def test_a_real_docx_passes_and_the_pointer_is_rewound() -> None:
    upload = docx_upload(lambda document: document.add_paragraph("Kế toán trưởng"))
    validate_document(upload, "type", "size")
    assert upload.tell() == 0
    check_docx_archive(upload, "type")
    assert upload.tell() == 0


@pytest.mark.parametrize("build", [many_entries_docx, inflating_docx])
def test_the_worker_never_opens_an_oversized_docx(build: Any) -> None:
    with mock.patch("docx.Document") as document:
        assert extract_text(build()) == ""
    document.assert_not_called()


@pytest.mark.parametrize("stage", ["open", "cut"])
def test_a_pdf_the_reader_refuses_is_logged_without_its_content(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, stage: str
) -> None:
    """pypdf can quote raw bytes of the file in its message."""
    refuse = mock.Mock(side_effect=ValueError("b'Velapay salary 9000'"))
    if stage == "open":
        monkeypatch.setattr("pypdf.PdfReader", refuse)
        data = b"%PDF-1.4 " + b"x" * documents.MAX_UNREADABLE_PDF_BYTES
    else:
        data = make_long_pdf("Velapay", MAX_PDF_PAGES + 1)
        monkeypatch.setattr("pypdf.PdfWriter.add_page", refuse)

    assert first_pages(data) is None

    assert "skipping Claude (ValueError)" in caplog.text
    assert "Velapay" not in caplog.text
