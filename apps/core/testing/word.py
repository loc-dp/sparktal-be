"""A DOCX writer for tests."""

import io

from docx import Document

from apps.core.documents import MAX_SOURCE_CHARS

# Two different lines, taken in turn: a DOCX read drops a line that repeats the one before.
FILLER = ("Worked closely with the team on internal tooling. " * 2, "Reviewed pull requests. " * 4)


def make_long_docx(head: str, tail: str) -> bytes:
    """A DOCX of `head`, then more than MAX_SOURCE_CHARS characters of filler, then `tail`."""
    document = Document()
    document.add_paragraph(head)
    written = 0
    while written <= MAX_SOURCE_CHARS:
        line = FILLER[len(document.paragraphs) % 2].strip()
        document.add_paragraph(line)
        written += len(line)
    document.add_paragraph(tail)
    out = io.BytesIO()
    document.save(out)
    return out.getvalue()
