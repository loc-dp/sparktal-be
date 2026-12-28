"""No two uploads may share a key in the bucket, also when they arrive at the same moment."""

from __future__ import annotations

import re
import threading
from collections.abc import Callable
from io import BytesIO
from typing import Any
from unittest.mock import Mock

import pytest
from django.core.exceptions import SuspiciousFileOperation
from django.core.files.base import ContentFile, File
from django.db import connection
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, CvParse
from apps.candidates.tests.factories import CandidateFactory
from apps.companies.models import Company
from apps.core import staging_scrub
from apps.core.storage import RandomNameS3Storage, random_part
from apps.core.testing.pdf import make_pdf
from apps.jobs.models import JdParse, Job
from apps.recruiters.models import RecruiterProfile
from apps.recruiters.tests.factories import RecruiterProfileFactory

NAME = "cvs/2026/12/cv.pdf"


class FakeBucket(RandomNameS3Storage):
    """The real naming over a dict: like S3, a put overwrites and nothing reserves a name.

    With `parties`, that many uploads wait for each other between choosing a name and writing.
    """

    def __init__(self, parties: int = 1) -> None:
        super().__init__(bucket_name="b", file_overwrite=False)
        self.objects: dict[str, bytes] = {}
        self.together = threading.Barrier(parties, timeout=10)

    def exists(self, name: str) -> bool:
        return name in self.objects

    def _save(self, name: str, content: File[bytes]) -> str:
        self.together.wait()
        content.seek(0)
        self.objects[name] = content.read()
        return name

    def _open(self, name: str, mode: str = "rb") -> File[bytes]:
        return File(BytesIO(self.objects[name]), name=name)

    def delete(self, name: str) -> None:
        self.objects.pop(name, None)


# ---- the name ----


def test_the_same_name_never_comes_back(monkeypatch: pytest.MonkeyPatch) -> None:
    storage = RandomNameS3Storage(bucket_name="b", file_overwrite=False)
    monkeypatch.setattr(storage, "exists", lambda name: False)

    names = {storage.get_available_name(NAME, max_length=100) for _ in range(100)}

    assert len(names) == 100
    assert all(re.fullmatch(r"cvs/2026/12/cv_[0-9a-f]{16}\.pdf", name) for name in names)


def test_a_long_name_is_cut_and_keeps_its_random_part_and_extension() -> None:
    storage = RandomNameS3Storage(bucket_name="b")
    long = f"cvs/2026/12/{'Nguyễn_Thị_Hằng_' * 20}.docx"

    first, second = (storage.get_available_name(long, max_length=100) for _ in range(2))

    assert len(first) == 100
    assert re.fullmatch(r"cvs/2026/12/Nguyễn_.*_[0-9a-f]{16}\.docx", first)
    assert first != second


def test_the_random_part_can_be_read_back_from_a_key() -> None:
    name = FakeBucket().get_available_name(NAME)

    part = random_part(name)
    assert part is not None
    assert name == f"cvs/2026/12/cv_{part}.pdf"
    assert random_part(NAME) is None
    assert random_part("cvs/2026/12/cv_0123456789abcdef_final.pdf") is None


def test_a_column_too_short_for_the_random_part_is_refused() -> None:
    with pytest.raises(SuspiciousFileOperation):
        RandomNameS3Storage(bucket_name="b").get_available_name(NAME, max_length=20)


@pytest.mark.django_db
def test_the_staging_placeholder_keeps_its_fixed_key(monkeypatch: pytest.MonkeyPatch) -> None:
    """Rows are compared with this key, so a second scrub must find the first one's file."""
    bucket = FakeBucket()
    monkeypatch.setattr(staging_scrub, "default_storage", bucket)

    keys = [staging_scrub.placeholder_key() for _ in range(2)]

    assert keys == [staging_scrub.PLACEHOLDER_KEY] * 2
    assert list(bucket.objects) == [staging_scrub.PLACEHOLDER_KEY]


# ---- two requests at once, through the real endpoints ----


def at_once(*calls: Callable[[], Any]) -> list[Any]:
    """Run each call in its own thread and database connection; return the responses."""
    responses: list[Any] = [None] * len(calls)

    def run(index: int, call: Callable[[], Any]) -> None:
        try:
            responses[index] = call()
        finally:
            connection.close()

    threads = [threading.Thread(target=run, args=item) for item in enumerate(calls)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    return responses


def use_bucket(monkeypatch: pytest.MonkeyPatch, model: Any, field: str) -> FakeBucket:
    bucket = FakeBucket(parties=2)
    monkeypatch.setattr(model._meta.get_field(field), "storage", bucket)
    return bucket


@pytest.mark.django_db(transaction=True)
def test_a_double_submission_keeps_the_file_of_the_one_that_won(
    recruiter_client: APIClient,
    recruiter_profile: RecruiterProfile,
    joined_job: Job,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    bucket = use_bucket(monkeypatch, Application, "cv_file")
    candidate: Candidate = CandidateFactory(owner=recruiter_profile)
    pdf = make_pdf("Truong My Hanh")

    def submit() -> Any:
        return recruiter_client.post(
            f"/api/v1/jobs/{joined_job.pk}/submissions",
            {
                "candidate_id": str(candidate.pk),
                "reason_for_leaving": "Limited growth",
                "motivation": "Larger projects",
                "cv_file": ContentFile(pdf, name="cv.pdf"),
            },
            format="multipart",
        )

    responses = at_once(submit, submit)

    assert sorted(response.status_code for response in responses) == [201, 409]
    assert bucket.objects == {Application.objects.get().cv_file.name: pdf}


@pytest.mark.django_db(transaction=True)
def test_two_uploads_for_the_last_jd_slot_keep_the_file_of_the_one_that_won(
    client_for: Callable[[User], APIClient],
    company_ta: User,
    company: Company,
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.JD_PARSE_MODEL = "claude-sonnet-5-5"
    settings.JD_PARSE_DAILY_LIMIT = 1
    monkeypatch.setattr("apps.jobs.jd_api.parse_jd", Mock())
    bucket = use_bucket(monkeypatch, JdParse, "file")
    client = client_for(company_ta)
    pdf = make_pdf("Senior Accountant")

    def post() -> Any:
        return client.post(
            "/api/v1/jd-parses", {"file": ContentFile(pdf, name="jd.pdf")}, format="multipart"
        )

    responses = at_once(post, post)

    assert sorted(response.status_code for response in responses) == [202, 429]
    assert bucket.objects == {JdParse.objects.get().file.name: pdf}


@pytest.mark.django_db(transaction=True)
def test_two_different_cvs_with_one_name_stay_two_files(
    client_for: Callable[[User], APIClient], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("apps.candidates.api.parse_cv", Mock())
    bucket = use_bucket(monkeypatch, CvParse, "file")
    owners: list[Any] = [RecruiterProfileFactory(), RecruiterProfileFactory()]
    pdfs = [make_pdf("Truong My Hanh"), make_pdf("Pham Minh Quan")]
    clients = [client_for(owner.user) for owner in owners]

    def upload(index: int) -> Any:
        file = ContentFile(pdfs[index], name="CV.pdf")
        return clients[index].post("/api/v1/cv-parses", {"file": file}, format="multipart")

    responses = at_once(lambda: upload(0), lambda: upload(1))

    assert [response.status_code for response in responses] == [202, 202]
    for owner, pdf in zip(owners, pdfs, strict=True):
        with CvParse.objects.get(owner=owner).file.open("rb") as handle:
            assert handle.read() == pdf
    assert len(bucket.objects) == 2
