"""`submit_candidate` owns its transaction, its locks and the CV it stores."""

from typing import Any

import pytest
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage

from apps.candidates import submissions
from apps.candidates.models import Application, Candidate, Stage
from apps.candidates.submissions import AlreadySubmitted, NoCv, submit_candidate
from apps.candidates.tests.factories import CandidateFactory
from apps.core.testing.pdf import make_pdf
from apps.core.testing.uploads import watch_uploads
from apps.jobs.models import Job
from apps.recruiters.models import RecruiterProfile

pytestmark = pytest.mark.django_db

PDF = make_pdf("Pool CV")


@pytest.fixture
def candidate(recruiter_profile: RecruiterProfile) -> Candidate:
    built: Candidate = CandidateFactory(owner=recruiter_profile)
    return built


@pytest.fixture
def pool_candidate(candidate: Candidate) -> Candidate:
    candidate.cv_filename = "original.pdf"
    candidate.cv_file.save("original.pdf", ContentFile(PDF))
    return candidate


def submit(job: Job, candidate: Candidate, **fields: Any) -> Application:
    return submit_candidate(
        **{
            "job": job,
            "recruiter": candidate.owner,
            "candidate": candidate,
            "cv_file": None,
            "reason_for_leaving": "Limited growth",
            "motivation": "Larger projects",
            "other_notes": "",
            "consultant_note": "",
            **fields,
        }
    )


def test_submit_creates_a_new_application_with_the_pool_cv(
    joined_job: Job, pool_candidate: Candidate
) -> None:
    application = submit(joined_job, pool_candidate)

    stored = Application.objects.get(pk=application.pk)
    assert (stored.stage, stored.cv_filename) == (Stage.NEW, "original.pdf")
    assert stored.cv_file.name != pool_candidate.cv_file.name
    with stored.cv_file.open("rb") as handle:
        assert handle.read() == PDF


def test_second_submit_raises_already_submitted_and_keeps_one_blob(
    joined_job: Job, pool_candidate: Candidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    with watch_uploads(monkeypatch) as seen:
        first = submit(joined_job, pool_candidate)
        with pytest.raises(AlreadySubmitted):
            submit(joined_job, pool_candidate)

    assert [name for name, _ in seen] == [first.cv_file.name]
    assert default_storage.exists(first.cv_file.name)
    assert Application.objects.count() == 1


def test_submit_without_any_cv_raises_no_cv(joined_job: Job, candidate: Candidate) -> None:
    with pytest.raises(NoCv):
        submit(joined_job, candidate)

    assert not Application.objects.exists()


def test_failure_after_the_blob_write_deletes_it(
    joined_job: Job, pool_candidate: Candidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    names: list[str] = []

    def record_then_fail(application: Application) -> None:
        names.append(application.cv_file.name)
        assert default_storage.exists(application.cv_file.name)
        raise RuntimeError("boom")

    monkeypatch.setattr(submissions, "emit_new_cv", record_then_fail)

    with pytest.raises(RuntimeError, match="boom"):
        submit(joined_job, pool_candidate)

    [name] = names
    assert not default_storage.exists(name)
    assert not Application.objects.exists()
