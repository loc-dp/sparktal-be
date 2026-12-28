import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.http import Http404

from apps.candidates.models import Candidate
from apps.core.http import content_disposition, open_or_404


def test_ascii_names_keep_a_plain_filename() -> None:
    header = content_disposition("cv.pdf")

    assert header == "attachment; filename=\"cv.pdf\"; filename*=UTF-8''cv.pdf"


def test_vietnamese_names_get_an_ascii_fallback_and_rfc5987() -> None:
    header = content_disposition("Nguyễn Thị Hằng.pdf")

    assert 'filename="Nguyen Thi Hang.pdf"' in header
    assert "filename*=UTF-8''Nguy%E1%BB%85n%20Th%E1%BB%8B%20H%E1%BA%B1ng.pdf" in header


def test_quotes_and_paths_cannot_escape_the_header() -> None:
    header = content_disposition('../../etc/pa"sswd.pdf')

    assert ".." not in header.split("filename=")[1].split(";")[0]
    assert '\\"' not in header


def test_inline_disposition() -> None:
    assert content_disposition("cv.pdf", inline=True).startswith("inline;")


def test_a_stored_file_opens() -> None:
    name = default_storage.save("open-or-404/cv.pdf", ContentFile(b"%PDF-1.4"))

    with open_or_404(Candidate(cv_file=name).cv_file) as handle:
        assert handle.read() == b"%PDF-1.4"


@pytest.mark.parametrize("name", ["", "open-or-404/gone.pdf"], ids=["no file", "blob gone"])
def test_a_missing_stored_file_is_404(name: str) -> None:
    with pytest.raises(Http404):
        open_or_404(Candidate(cv_file=name).cv_file)
