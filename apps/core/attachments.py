from __future__ import annotations

import zipfile
from pathlib import Path
from typing import Any

from django.core.exceptions import ValidationError
from django.core.files.base import File
from django.core.files.uploadedfile import UploadedFile
from PIL import Image, UnidentifiedImageError

from apps.core.errors import coded, with_params

MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
ALLOWED_EXTENSIONS = (".pdf", ".docx", ".png", ".jpg", ".jpeg")
TYPE_MESSAGE = coded("Only PDF, DOCX, PNG or JPG files can be attached.", "chat_file_type")
SIZE_MESSAGE = coded("Attachments must be 10 MB or smaller.", "chat_file_size")
PDF_MAGIC = b"%PDF-"
# Some exporters (TopCV, pdf-lib) write a newline or two before the header; readers accept it.
PDF_LEADING_WHITESPACE = b" \t\r\n\x0c"
PDF_HEADER_WINDOW = 1024
DOCX_ENTRY = "word/document.xml"
IMAGE_FORMATS = {".png": {"PNG"}, ".jpg": {"JPEG"}, ".jpeg": {"JPEG"}}
# Match company logo/banner guards so chat attachments cannot smuggle decompression bombs.
MAX_SOURCE_PIXELS = 25_000_000
MAX_SOURCE_SIDE = 12_000
# A DOCX is a ZIP: a few KB of deflated zeros can claim gigabytes, so both are capped before
# anything is decompressed. A real CV or JD has tens of entries and a few MB of XML.
MAX_DOCX_ENTRIES = 2000
MAX_DOCX_UNCOMPRESSED_BYTES = 50 * 1024 * 1024


def check_docx_archive(
    upload: File[Any], message: str = "This file does not look like a real DOCX."
) -> None:
    """Refuse a DOCX that is not a ZIP, has too many entries or would inflate too far.

    Only the central directory is read; nothing is decompressed. The pointer is rewound.
    """
    mismatch = ValidationError(message, code=with_params("file_content_mismatch", type="DOCX"))
    upload.seek(0)
    try:
        with zipfile.ZipFile(upload) as archive:
            entries = archive.infolist()
    except zipfile.BadZipFile as error:
        raise mismatch from error
    finally:
        upload.seek(0)
    if len(entries) > MAX_DOCX_ENTRIES:
        raise mismatch
    if sum(entry.file_size for entry in entries) > MAX_DOCX_UNCOMPRESSED_BYTES:
        raise mismatch


def _mismatch(extension: str) -> ValidationError:
    kind = extension.lstrip(".").upper()
    return ValidationError(
        f"This file does not look like a real {kind}.",
        code=with_params("file_content_mismatch", type=kind),
    )


def _check_pdf(upload: UploadedFile[Any]) -> None:
    head = upload.read(PDF_HEADER_WINDOW).lstrip(PDF_LEADING_WHITESPACE)
    if not head.startswith(PDF_MAGIC):
        raise _mismatch(".pdf")


def _check_docx(upload: UploadedFile[Any]) -> None:
    check_docx_archive(upload, "This file does not look like a real DOCX.")
    try:
        with zipfile.ZipFile(upload) as archive:
            names = archive.namelist()
    except zipfile.BadZipFile as error:
        raise _mismatch(".docx") from error
    if DOCX_ENTRY not in names:
        raise _mismatch(".docx")


def _check_image(upload: UploadedFile[Any], extension: str) -> None:
    try:
        image = Image.open(upload)
        width, height = image.size
        if (
            width > MAX_SOURCE_SIDE
            or height > MAX_SOURCE_SIDE
            or width * height > MAX_SOURCE_PIXELS
        ):
            raise _mismatch(extension)
        image.verify()
    except (
        UnidentifiedImageError,
        OSError,
        ValueError,
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
    ) as error:
        raise _mismatch(extension) from error
    if image.format not in IMAGE_FORMATS[extension]:
        raise _mismatch(extension)


def validate_attachment(upload: UploadedFile[Any]) -> None:
    extension = Path(upload.name or "").suffix.lower()
    if extension not in ALLOWED_EXTENSIONS:
        raise ValidationError(TYPE_MESSAGE)
    if (upload.size or 0) > MAX_ATTACHMENT_BYTES:
        raise ValidationError(SIZE_MESSAGE)

    upload.seek(0)
    try:
        if extension == ".pdf":
            _check_pdf(upload)
        elif extension == ".docx":
            _check_docx(upload)
        else:
            _check_image(upload, extension)
    finally:
        upload.seek(0)
