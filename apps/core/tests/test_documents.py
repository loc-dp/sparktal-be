import base64
import io
import zipfile
from types import SimpleNamespace
from typing import Any
from unittest import mock

import anthropic
import pytest
from django.core.exceptions import ValidationError
from django.core.files.uploadedfile import SimpleUploadedFile
from docx import Document
from pydantic import BaseModel
from pypdf import PdfReader, PdfWriter

from apps.core.documents import (
    MAX_DOCUMENT_BYTES,
    MAX_DOCX_ENTRIES,
    MAX_DOCX_UNCOMPRESSED_BYTES,
    MAX_PDF_PAGES,
    MAX_SOURCE_CHARS,
    check_docx_archive,
    extract_text,
    is_scanned,
    read_with_claude,
    source_block,
    validate_document,
)
from apps.core.testing.pdf import make_pdf


class Shape(BaseModel):
    title: str | None


def ask(response: Any = None, error: Exception | None = None, **overrides: Any) -> Any:
    def parse(**_: Any) -> Any:
        if error is not None:
            raise error
        return response

    return read_with_claude(
        SimpleNamespace(messages=SimpleNamespace(parse=parse)),
        **{
            "model": "claude-sonnet-5-5",
            "source": {"type": "text", "text": "<jd>x</jd>"},
            "instructions": "Read it.",
            "output_format": Shape,
            "max_tokens": 100,
            "output_config": {"effort": "low"},
            "label": "JD",
            **overrides,
        },
    )


def reply(stop_reason: str = "end_turn", title: str = "Kế toán trưởng") -> SimpleNamespace:
    return SimpleNamespace(
        stop_reason=stop_reason,
        parsed_output=Shape(title=title) if stop_reason == "end_turn" else None,
        model="claude-sonnet-5-5-20261001",
        usage=SimpleNamespace(input_tokens=900, output_tokens=120),
        _request_id="req_doc",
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


def test_long_text_is_cut() -> None:
    block = source_block(b"PK", "cv.docx", "x" * (MAX_SOURCE_CHARS + 500), "cv")

    assert block == {"type": "text", "text": f"<cv>\n{'x' * MAX_SOURCE_CHARS}\n</cv>"}


def test_no_text_and_no_pdf_means_nothing_to_send() -> None:
    assert source_block(b"\xd0\xcf", "jd.doc", "", "jd") is None


def test_a_reply_returns_fields_model_and_tokens() -> None:
    read = ask(reply())

    assert read.fields == {"title": "Kế toán trưởng"}
    assert read.model == "claude-sonnet-5-5-20261001"
    assert (read.input_tokens, read.output_tokens) == (900, 120)


def test_an_unusable_reply_keeps_its_cost_and_logs_the_label(
    caplog: pytest.LogCaptureFixture,
) -> None:
    read = ask(reply(stop_reason="max_tokens"))

    assert read.fields is None
    assert read.output_tokens == 120
    assert "Claude JD parse stopped with max_tokens" in caplog.text


def test_an_api_error_returns_nothing() -> None:
    assert ask(error=anthropic.APIConnectionError(request=None)) is None


def test_a_broken_reply_is_logged_without_its_content(caplog: pytest.LogCaptureFixture) -> None:
    assert ask(error=ValueError("raw reply: Velapay secret salary 99")) is None
    assert "Claude JD parse returned unusable output (ValueError)" in caplog.text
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
