import logging
import zipfile
from datetime import timedelta
from io import BytesIO
from typing import Any, cast
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import pytest
from django.core.files.storage import FileSystemStorage
from django.db import DatabaseError
from django.db.models import QuerySet
from django.db.models.fields.files import FieldFile
from django.utils import timezone
from storages.backends.s3 import S3Storage

from apps.accounts.models import User
from apps.candidates.tests.factories import ApplicationFactory
from apps.exports.links import DOWNLOAD_URL_SECONDS, presigned_download_url
from apps.exports.models import CvExport, CvExportStatus
from apps.exports.tasks import MANIFEST_NAME, build_cv_export, zip_filename
from apps.exports.tests.factories import CvExportFactory
from apps.jobs.models import Job
from apps.jobs.tests.factories import join_job_team

pytestmark = pytest.mark.django_db


@pytest.fixture
def finished_export(job: Job, company_ta: User, recruiter_profile: Any) -> CvExport:
    application = ApplicationFactory(job=job, recruiter=recruiter_profile)
    export = cast(
        CvExport,
        CvExportFactory(job=job, requested_by=company_ta, application_ids=[application.id]),
    )
    build_cv_export(str(export.pk))
    export.refresh_from_db()
    return export


@pytest.fixture
def sign(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Stands in for the signing, so a test can tell whether a link was made at all."""
    signed = Mock(return_value="https://bucket.example/cv-exports/a.zip?X-Amz-Signature=abc")
    monkeypatch.setattr("apps.exports.api.presigned_download_url", signed)
    return signed


@pytest.fixture
def export_on_s3(finished_export: CvExport, monkeypatch: pytest.MonkeyPatch) -> CvExport:
    """A finished export on an S3 storage that signs offline and contacts nothing."""
    storage = S3Storage(
        bucket_name="exports",
        access_key="test-key",
        secret_key="test-secret",
        endpoint_url="https://x.r2.cloudflarestorage.com",
        region_name="auto",
        signature_version="s3v4",
    )
    monkeypatch.setattr(storage, "exists", lambda name: True)
    monkeypatch.setattr(CvExport._meta.get_field("file"), "storage", storage)
    return CvExport.objects.get(pk=finished_export.pk)


def test_status_endpoint_reports_done_with_a_download_url(
    client_for: Any, company_ta: User, finished_export: CvExport
) -> None:
    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "done"
    assert body["file_count"] == 1
    assert body["download_url"].endswith(f"/api/v1/cv-exports/{finished_export.pk}/download")


def test_status_endpoint_reports_failure_without_a_url(
    client_for: Any, company_ta: User, job: Job
) -> None:
    export = CvExportFactory(job=job, requested_by=company_ta)
    export.mark_failed("CV file is missing for Lê Văn A (cv.pdf).")

    body = client_for(company_ta).get(f"/api/v1/cv-exports/{export.pk}").json()

    assert body["status"] == "failed"
    assert body["download_url"] is None
    assert "Lê Văn A" in body["error"]


def test_download_streams_the_zip_and_records_who_took_it(
    client_for: Any, company_ta: User, finished_export: CvExport
) -> None:
    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    assert "attachment;" in response["Content-Disposition"]
    assert response["X-Content-Type-Options"] == "nosniff"
    with zipfile.ZipFile(BytesIO(b"".join(response.streaming_content))) as archive:
        assert MANIFEST_NAME in archive.namelist()
    finished_export.refresh_from_db()
    assert finished_export.downloaded_by == company_ta
    assert finished_export.downloaded_at is not None


@pytest.mark.parametrize("status", [CvExportStatus.QUEUED, CvExportStatus.RUNNING])
def test_downloading_before_it_is_ready_is_409(
    client_for: Any, company_ta: User, job: Job, status: str
) -> None:
    export = CvExportFactory(job=job, requested_by=company_ta, status=status)

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{export.pk}/download")

    assert response.status_code == 409
    assert "not ready" in response.json()["detail"].lower()


def test_downloading_a_failed_export_is_409(client_for: Any, company_ta: User, job: Job) -> None:
    export = CvExportFactory(job=job, requested_by=company_ta)
    export.mark_failed("boom")

    assert client_for(company_ta).get(f"/api/v1/cv-exports/{export.pk}/download").status_code == 409


def test_downloading_an_expired_export_is_410(
    client_for: Any, company_ta: User, finished_export: CvExport
) -> None:
    CvExport.objects.filter(pk=finished_export.pk).update(
        expires_at=timezone.now() - timedelta(minutes=1)
    )

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 410
    assert "expired" in response.json()["detail"].lower()


def test_permission_matrix(
    client_for: Any,
    api_client: Any,
    job: Job,
    company_admin: User,
    company_hm: User,
    other_company_admin: User,
    recruiter_user: User,
    finished_export: CvExport,
) -> None:
    status_url = f"/api/v1/cv-exports/{finished_export.pk}"
    download_url = f"{status_url}/download"

    assert client_for(company_admin).get(status_url).status_code == 200
    assert client_for(company_admin).get(download_url).status_code == 200
    assert client_for(company_hm).get(status_url).status_code == 404
    assert client_for(company_hm).get(download_url).status_code == 404
    join_job_team(company_hm, job)
    assert client_for(company_hm).get(status_url).status_code == 200
    assert client_for(other_company_admin).get(status_url).status_code == 404
    assert client_for(other_company_admin).get(download_url).status_code == 404
    assert client_for(recruiter_user).get(status_url).status_code == 404
    assert api_client.get(status_url).status_code == 403


def test_download_redirects_to_storage_when_it_can_sign_a_link(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 302
    assert response["Location"] == sign.return_value
    assert response["Cache-Control"] == "no-store"
    assert response.content == b""
    finished_export.refresh_from_db()
    assert finished_export.downloaded_by == company_ta
    assert finished_export.downloaded_at is not None


def test_the_zip_is_named_after_the_job_not_after_its_storage_key(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    storage = finished_export.file.storage
    finished_export.file.name = storage.save("cv-exports/x_0123456789abcdef.zip", BytesIO(b"zip"))
    finished_export.save(update_fields=["file"])

    client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    [(_, filename)] = [call.args for call in sign.call_args_list]
    assert filename == zip_filename(finished_export)
    assert filename.startswith("senior-backend-engineer-cvs-")


def test_head_describes_the_zip_without_a_link_or_a_recorded_download(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    response = client_for(company_ta).head(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 200
    assert response["Content-Type"] == "application/zip"
    assert response["Content-Length"] == str(finished_export.file.size)
    assert "Location" not in response
    sign.assert_not_called()
    finished_export.refresh_from_db()
    assert finished_export.downloaded_at is None
    assert finished_export.downloaded_by is None


def test_an_expired_export_is_410_and_nothing_is_signed(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    CvExport.objects.filter(pk=finished_export.pk).update(expires_at=timezone.now())

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 410
    assert response.json()["code"] == "export_expired"
    sign.assert_not_called()


def test_an_export_whose_blob_is_gone_is_410_and_nothing_is_signed(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    finished_export.file.storage.delete(finished_export.file.name)

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 410
    sign.assert_not_called()
    finished_export.refresh_from_db()
    assert finished_export.downloaded_at is None


def test_a_blob_that_goes_before_it_is_opened_is_410_and_no_download_is_recorded(
    client_for: Any, company_ta: User, finished_export: CvExport, monkeypatch: pytest.MonkeyPatch
) -> None:
    storage = finished_export.file.storage
    storage.delete(finished_export.file.name)
    monkeypatch.setattr(FileSystemStorage, "exists", lambda self, name: True)

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    assert response.status_code == 410
    assert response.json()["code"] == "export_expired"
    finished_export.refresh_from_db()
    assert finished_export.downloaded_at is None


def test_a_link_that_cannot_be_signed_records_no_download(
    client_for: Any, company_ta: User, finished_export: CvExport, sign: Mock
) -> None:
    sign.side_effect = RuntimeError("no credentials to sign with")

    with pytest.raises(RuntimeError, match="no credentials"):
        client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    finished_export.refresh_from_db()
    assert finished_export.downloaded_at is None
    assert finished_export.downloaded_by is None


def test_the_zip_is_closed_when_the_download_cannot_be_recorded(
    client_for: Any, company_ta: User, finished_export: CvExport, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[FieldFile] = []
    real_open, real_update = FieldFile.open, QuerySet.update

    def open_and_keep(self: FieldFile, mode: str = "rb") -> Any:
        opened.append(real_open(self, mode))
        return opened[-1]

    def lose_the_database(self: Any, **values: Any) -> int:
        if self.model is CvExport:
            raise DatabaseError("connection lost")
        return real_update(self, **values)

    monkeypatch.setattr(FieldFile, "open", open_and_keep)
    monkeypatch.setattr(QuerySet, "update", lose_the_database)

    with pytest.raises(DatabaseError):
        client_for(company_ta).get(f"/api/v1/cv-exports/{finished_export.pk}/download")

    [handle] = opened
    assert handle.closed


def test_no_access_is_404_and_nothing_is_signed(
    client_for: Any, other_company_admin: User, finished_export: CvExport, sign: Mock
) -> None:
    response = client_for(other_company_admin).get(
        f"/api/v1/cv-exports/{finished_export.pk}/download"
    )

    assert response.status_code == 404
    sign.assert_not_called()


def signed_query(url: str | None) -> dict[str, str]:
    assert url is not None
    return {name: values[0] for name, values in parse_qs(urlsplit(url).query).items()}


def test_the_link_is_signed_for_two_minutes_with_the_file_name(export_on_s3: CvExport) -> None:
    url = presigned_download_url(export_on_s3, "kế toán.zip")

    query = signed_query(url)
    assert query["X-Amz-Algorithm"] == "AWS4-HMAC-SHA256"
    assert query["X-Amz-Expires"] == str(DOWNLOAD_URL_SECONDS) == "120"
    assert query["response-content-type"] == "application/zip"
    assert query["response-content-disposition"] == (
        "attachment; filename=\"ke toan.zip\"; filename*=UTF-8''k%E1%BA%BF%20to%C3%A1n.zip"
    )


def test_the_link_does_not_outlive_the_export(export_on_s3: CvExport) -> None:
    export_on_s3.expires_at = timezone.now() + timedelta(seconds=30)
    query = signed_query(presigned_download_url(export_on_s3, "a.zip"))
    assert 1 <= int(query["X-Amz-Expires"]) <= 30

    # Expired between the check and the signing: S3 takes no lifetime under a second.
    export_on_s3.expires_at = timezone.now() - timedelta(seconds=5)
    assert signed_query(presigned_download_url(export_on_s3, "a.zip"))["X-Amz-Expires"] == "1"


def test_local_storage_has_no_link(finished_export: CvExport) -> None:
    assert presigned_download_url(finished_export, "a.zip") is None


def test_the_signed_link_is_only_in_the_location_header(
    client_for: Any,
    company_ta: User,
    export_on_s3: CvExport,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO)  # the level the root logger has in every environment

    response = client_for(company_ta).get(f"/api/v1/cv-exports/{export_on_s3.pk}/download")

    assert response.status_code == 302
    assert "X-Amz-Signature=" in response["Location"]
    assert response.content == b""
    assert "X-Amz-" not in caplog.text
    row = CvExport.objects.filter(pk=export_on_s3.pk).values().get()
    assert "X-Amz-" not in str(row)
