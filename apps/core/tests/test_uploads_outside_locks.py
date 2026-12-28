"""An upload to object storage may take seconds, so it ends before a request takes any lock.

The re-check under the lock decides. A file stored for a request it then refuses is deleted; a
file whose row was committed never is.
"""

from __future__ import annotations

import hashlib
import logging
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from unittest.mock import Mock

import psycopg
import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import DataError, OperationalError, connection, transaction
from django.db.models import Model
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, CvParse, CvParseReader, CvParseStatus
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory, CvParseFactory
from apps.companies.models import Company
from apps.core.files import staged_file
from apps.core.storage import RandomNameS3Storage, random_part
from apps.core.testing.pdf import make_pdf
from apps.core.testing.uploads import watch_uploads
from apps.jobs.models import JdParse, Job
from apps.jobs.tests.factories import JdParseFactory
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

PDF = make_pdf("Truong My Hanh")


def upload() -> ContentFile[bytes]:
    return ContentFile(PDF, name="cv.pdf")


@dataclass
class Endpoint:
    """One endpoint that stores an upload, ready to be called."""

    model: type[Model]
    file_field: str
    post: Callable[[], Any]


@pytest.fixture
def jd_parse(client_for: Callable[[User], APIClient], company_ta: User, settings: Any) -> Endpoint:
    settings.ANTHROPIC_API_KEY = "test-key"
    settings.JD_PARSE_MODEL = "claude-sonnet-5-5"
    client = client_for(company_ta)
    return Endpoint(
        JdParse,
        "file",
        lambda: client.post("/api/v1/jd-parses", {"file": upload()}, format="multipart"),
    )


@pytest.fixture
def cv_parse(recruiter_client: APIClient) -> Endpoint:
    return Endpoint(
        CvParse,
        "file",
        lambda: recruiter_client.post("/api/v1/cv-parses", {"file": upload()}, format="multipart"),
    )


@pytest.fixture
def candidate(recruiter_profile: RecruiterProfile) -> Candidate:
    built: Candidate = CandidateFactory(owner=recruiter_profile)
    return built


@pytest.fixture
def submission(recruiter_client: APIClient, joined_job: Job, candidate: Candidate) -> Endpoint:
    def post() -> Any:
        return recruiter_client.post(
            f"/api/v1/jobs/{joined_job.pk}/submissions",
            {
                "candidate_id": str(candidate.pk),
                "reason_for_leaving": "Limited growth",
                "motivation": "Larger projects",
                "cv_file": upload(),
            },
            format="multipart",
        )

    return Endpoint(Application, "cv_file", post)


@pytest.fixture(params=["jd_parse", "cv_parse", "submission"])
def endpoint(request: pytest.FixtureRequest) -> Endpoint:
    built: Endpoint = request.getfixturevalue(request.param)
    return built


def test_the_upload_ends_before_any_lock(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    with watch_uploads(monkeypatch) as seen:
        response = endpoint.post()

    assert response.status_code in (201, 202), response.content
    assert [locks for _, locks in seen] == [[]]
    [row] = endpoint.model._default_manager.all()
    file = getattr(row, endpoint.file_field)
    assert file.name == seen[0][0]
    with file.open("rb") as handle:
        assert handle.read() == PDF


def test_a_copy_of_the_pool_cv_is_stored_before_any_lock(
    recruiter_client: APIClient,
    joined_job: Job,
    candidate: Candidate,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    candidate.cv_file.save("pool.pdf", upload())

    with watch_uploads(monkeypatch) as seen:
        response = recruiter_client.post(
            f"/api/v1/jobs/{joined_job.pk}/submissions",
            {
                "candidate_id": str(candidate.pk),
                "reason_for_leaving": "Limited growth",
                "motivation": "Larger projects",
            },
            format="multipart",
        )

    assert response.status_code == 201, response.content
    assert [locks for _, locks in seen] == [[]]
    assert default_storage.exists(seen[0][0])


# ---- refused under the lock: the stored file goes away ----


@pytest.mark.parametrize(
    ("name", "counter", "code"),
    [
        ("jd_parse", "apps.jobs.jd_serializers.jd_parses_started", "jd_parse_quota"),
        ("cv_parse", "apps.candidates.serializers.parses_started", "cv_parse_quota"),
    ],
)
def test_a_quota_reached_during_the_upload_refuses_and_leaves_no_file(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    counter: str,
    code: str,
) -> None:
    endpoint: Endpoint = request.getfixturevalue(name)
    monkeypatch.setattr(counter, Mock(side_effect=[0, 999]))

    with watch_uploads(monkeypatch) as seen:
        response = endpoint.post()

    assert response.status_code == 429
    assert response.json()["code"] == code
    assert len(seen) == 1
    assert not default_storage.exists(seen[0][0])
    assert not endpoint.model._default_manager.exists()


def test_a_jd_quota_already_reached_stores_nothing(
    jd_parse: Endpoint, company: Company, settings: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    settings.JD_PARSE_DAILY_LIMIT = 1
    JdParseFactory(company=company)

    with watch_uploads(monkeypatch) as seen:
        response = jd_parse.post()

    assert response.status_code == 429
    assert seen == []


def test_a_cv_quota_already_reached_stores_nothing(
    cv_parse: Endpoint,
    recruiter_profile: RecruiterProfile,
    settings: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    settings.CV_PARSE_DAILY_LIMIT = 1
    CvParseFactory(owner=recruiter_profile)

    with watch_uploads(monkeypatch) as seen:
        response = cv_parse.post()

    assert response.status_code == 429
    assert seen == []


@pytest.mark.parametrize(
    "hook",
    ["lock_company_candidate_hashes", "find_duplicate"],
    ids=["seen by the check under the lock", "caught by the unique constraint"],
)
def test_a_rival_submission_during_the_upload_is_409_and_leaves_no_file(
    submission: Endpoint,
    joined_job: Job,
    candidate: Candidate,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
) -> None:
    """`find_duplicate` runs after the check, so a rival created there meets only the insert."""

    def rival_wins(*args: Any) -> None:
        ApplicationFactory(job=joined_job, candidate=candidate)

    monkeypatch.setattr(f"apps.candidates.submissions.{hook}", rival_wins)

    with watch_uploads(monkeypatch) as seen:
        response = submission.post()

    assert response.status_code == 409
    assert response.json()["code"] == "already_submitted"
    assert len(seen) == 2  # ours, then the rival's
    assert not default_storage.exists(seen[0][0])


# ---- a CV that was read before ----


@pytest.fixture
def earlier(recruiter_profile: RecruiterProfile) -> CvParse:
    built: CvParse = CvParseFactory(
        owner=recruiter_profile,
        status=CvParseStatus.DONE,
        reader=CvParseReader.CLAUDE,
        file_sha256=hashlib.sha256(PDF).hexdigest(),
        fields={"full_name": "Truong My Hanh"},
    )
    return built


def test_a_cv_read_before_is_not_stored_again(
    cv_parse: Endpoint, earlier: CvParse, monkeypatch: pytest.MonkeyPatch
) -> None:
    with watch_uploads(monkeypatch) as seen:
        response = cv_parse.post()

    assert response.json()["status"] == "done"
    assert seen == []


def test_a_cv_read_during_the_upload_is_reused_and_leaves_no_file(
    cv_parse: Endpoint, earlier: CvParse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.candidates.serializers.earlier_read", Mock(side_effect=[None, earlier])
    )

    with watch_uploads(monkeypatch) as seen:
        response = cv_parse.post()

    assert response.status_code == 202
    assert response.json()["fields"] == earlier.fields
    copy = CvParse.objects.get(pk=response.json()["id"])
    assert copy.reused
    assert not copy.file
    assert len(seen) == 1
    assert not default_storage.exists(seen[0][0])


def test_an_earlier_read_that_is_gone_under_the_lock_stores_the_file(
    cv_parse: Endpoint, earlier: CvParse, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "apps.candidates.serializers.earlier_read", Mock(side_effect=[earlier, None])
    )

    with watch_uploads(monkeypatch) as seen:
        response = cv_parse.post()

    assert response.json()["status"] == "queued"
    parse = CvParse.objects.get(pk=response.json()["id"])
    assert parse.file.name == seen[0][0]
    assert default_storage.exists(seen[0][0])


# ---- unexpected failures ----


def test_a_failure_inside_the_transaction_deletes_the_file_and_is_what_the_client_sees(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    save = endpoint.model.save

    def save_then_fail(row: Model, *args: Any, **kwargs: Any) -> None:
        save(row, *args, **kwargs)
        raise RuntimeError("boom")

    monkeypatch.setattr(endpoint.model, "save", save_then_fail)

    with watch_uploads(monkeypatch) as seen, pytest.raises(RuntimeError, match="boom"):
        endpoint.post()

    assert len(seen) == 1
    assert not default_storage.exists(seen[0][0])
    assert not endpoint.model._default_manager.exists()


@pytest.mark.django_db(transaction=True)
def test_a_failure_right_after_the_commit_keeps_the_file(
    endpoint: Endpoint, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Commit hooks run inside the `atomic()` exit, so one that raises skips the code after it."""
    save = endpoint.model.save

    def fail() -> None:
        raise RuntimeError("boom")

    def save_and_fail_later(row: Model, *args: Any, **kwargs: Any) -> None:
        save(row, *args, **kwargs)
        transaction.on_commit(fail)

    monkeypatch.setattr(endpoint.model, "save", save_and_fail_later)

    with watch_uploads(monkeypatch) as seen, pytest.raises(RuntimeError, match="boom"):
        endpoint.post()

    [row] = endpoint.model._default_manager.all()
    assert getattr(row, endpoint.file_field).name == seen[0][0]
    assert default_storage.exists(seen[0][0])


# ---- staged_file itself ----


def test_a_staged_file_is_named_by_the_field_and_fits_its_column() -> None:
    with staged_file(CvParse(), "file", f"{'a' * 200}.pdf", upload()) as staged:
        assert staged.name.startswith("cv-parses/")
        assert staged.name.endswith(".pdf")
        assert len(staged.name) <= 100
        assert default_storage.exists(staged.name)
        assert not staged.kept

    assert not default_storage.exists(staged.name)


def test_a_kept_file_stays() -> None:
    with staged_file(CvParse(), "file", "cv.pdf", upload()) as staged:
        staged.keep()

    assert default_storage.exists(staged.name)


PERSON = "Truong-My-Hanh"


@pytest.fixture
def bucket_names(monkeypatch: pytest.MonkeyPatch) -> None:
    """Name files as the bucket of production does: with a random part."""
    names = RandomNameS3Storage(bucket_name="b")
    monkeypatch.setattr(default_storage, "get_available_name", names.get_available_name)


def test_a_failed_delete_is_logged_without_the_file_name_or_hiding_the_first_error(
    bucket_names: None, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    parse = CvParse()
    # botocore puts the object's URL in its connection errors.
    refused = OSError(f"Could not connect to https://bucket.example/cv-parses/{PERSON}.pdf")
    monkeypatch.setattr(default_storage, "delete", Mock(side_effect=refused))

    with (
        caplog.at_level(logging.ERROR),
        pytest.raises(RuntimeError, match="boom"),
        staged_file(parse, "file", f"{PERSON}.pdf", upload()) as staged,
    ):
        raise RuntimeError("boom")

    assert f"candidates.CvParse {parse.pk} in cv-parses/" in caplog.text
    assert_logged(staged.name, "OSError", caplog)


def assert_logged(name: str, error: str, caplog: pytest.LogCaptureFixture) -> None:
    """The log names the error and the random part of the key, which finds the object in the
    bucket, and not the person."""
    part = random_part(name)
    assert part is not None
    [line] = [record.getMessage() for record in caplog.records if part in record.getMessage()]
    assert "candidates.CvParse" in line
    assert error in line
    assert PERSON not in caplog.text


# ---- staged_file when only the database knows whether a row uses the file ----


def lose_connection_at_commit(
    monkeypatch: pytest.MonkeyPatch, model: type[Model], *, committed: bool
) -> None:
    """Break the connection while the transaction that saves a `model` row commits."""
    save, commit = model.save, connection._commit

    def commit_and_break() -> None:
        monkeypatch.setattr(connection, "_commit", commit)
        if committed:
            commit()
        connection.connection.close()
        raise OperationalError("server closed the connection unexpectedly")

    def save_and_break_later(row: Model, *args: Any, **kwargs: Any) -> None:
        save(row, *args, **kwargs)
        monkeypatch.setattr(connection, "_commit", commit_and_break)

    monkeypatch.setattr(model, "save", save_and_break_later)


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize("committed", [True, False], ids=["committed", "not committed"])
def test_a_connection_lost_during_commit_keeps_the_file(
    endpoint: Endpoint,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    committed: bool,
) -> None:
    """Also when no row is there: Postgres may still be working on the COMMIT."""
    lose_connection_at_commit(monkeypatch, endpoint.model, committed=committed)

    with watch_uploads(monkeypatch) as seen, pytest.raises(OperationalError):
        endpoint.post()

    names = endpoint.model._default_manager.values_list(endpoint.file_field, flat=True)
    assert list(names) == ([seen[0][0]] if committed else [])
    assert default_storage.exists(seen[0][0])
    assert "the connection was lost, so its row may be committed" in caplog.text


def failed_with(cause: psycopg.Error) -> OperationalError:
    """What Django raises for an error of the driver."""
    error = OperationalError(*cause.args)
    error.__cause__ = cause
    return error


@pytest.mark.parametrize(
    "cause",
    [
        pytest.param(psycopg.errors.lookup("08006")("connection failure"), id="class 08"),
        pytest.param(psycopg.OperationalError("the connection is lost"), id="no SQLSTATE"),
    ],
)
def test_a_file_is_kept_when_the_connection_was_lost(
    bucket_names: None, caplog: pytest.LogCaptureFixture, cause: psycopg.Error
) -> None:
    with (
        pytest.raises(OperationalError),
        staged_file(CvParse(), "file", f"{PERSON}.pdf", upload()) as staged,
    ):
        raise failed_with(cause)

    assert default_storage.exists(staged.name)
    assert_logged(staged.name, "OperationalError", caplog)


@pytest.mark.parametrize("sqlstate", ["40P01", "55P03", "57014"])
def test_a_file_is_deleted_when_postgres_refused_and_the_connection_lives(
    caplog: pytest.LogCaptureFixture, sqlstate: str
) -> None:
    """A deadlock, a lock timeout and a cancelled query are `OperationalError` too."""
    with (
        pytest.raises(OperationalError),
        staged_file(CvParse(), "file", "cv.pdf", upload()) as staged,
    ):
        raise failed_with(psycopg.errors.lookup(sqlstate)("refused"))

    assert not default_storage.exists(staged.name)
    assert caplog.text == ""


def assert_kept_and_logged(name: str, error: str, caplog: pytest.LogCaptureFixture) -> None:
    assert default_storage.exists(name)
    assert_logged(name, error, caplog)


def test_a_file_is_kept_when_the_outer_transaction_is_marked_for_rollback(
    bucket_names: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        transaction.atomic(),
        staged_file(CvParse(), "file", f"{PERSON}.pdf", upload()) as staged,
    ):
        transaction.set_rollback(True)

    assert_kept_and_logged(staged.name, "TransactionManagementError", caplog)


def test_a_file_is_kept_when_the_outer_transaction_is_aborted(
    bucket_names: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    with (
        pytest.raises(DataError),
        transaction.atomic(),
        staged_file(CvParse(), "file", f"{PERSON}.pdf", upload()) as staged,
        connection.cursor() as cursor,
    ):
        cursor.execute("SELECT 1/0")

    assert_kept_and_logged(staged.name, "InternalError", caplog)


def test_a_file_is_deleted_when_only_a_nested_transaction_failed() -> None:
    with transaction.atomic():
        with (
            pytest.raises(DataError),
            staged_file(CvParse(), "file", "cv.pdf", upload()) as staged,
            transaction.atomic(),
            connection.cursor() as cursor,
        ):
            cursor.execute("SELECT 1/0")

        assert not default_storage.exists(staged.name)
