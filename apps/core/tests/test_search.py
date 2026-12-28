"""Search that ignores accents and case: `matches`, `f_unaccent`, their indexes, and every
endpoint that uses them."""

import unicodedata
from collections.abc import Callable
from typing import Any

import pytest
from django.db import connection
from django.db.models import QuerySet
from rest_framework.test import APIClient

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.candidates.models import Application, Candidate, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.models import Company
from apps.companies.tests.factories import CompanyFactory
from apps.core.search import matches
from apps.hiring.tests.factories import PlacementFactory
from apps.jobs.models import Job, JobStatus
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

NGUYEN = {"Nguyễn Văn An", "NGUYEN Thi Binh"}
DANG = {"Đặng Thu Hà", "Dang Quoc Bao"}
LITERAL = "100% Remote_Dev"

TONES = ("", "\u0300", "\u0301", "\u0309", "\u0303", "\u0323")
VOWELS = {"a": "aăâ", "e": "eê", "i": "i", "o": "oôơ", "u": "uư", "y": "y"}


def vietnamese_letters() -> dict[str, set[str]]:
    """Every letter of written Vietnamese under its plain letter: each vowel with each tone, the
    consonants, and the f, j, w, z of loanwords, in both cases."""
    letters = {
        plain: {unicodedata.normalize("NFC", vowel + tone) for vowel in vowels for tone in TONES}
        for plain, vowels in VOWELS.items()
    }
    letters |= {consonant: {consonant} for consonant in "bcdfghjklmnpqrstvwxz"}
    letters["d"].add("đ")
    return {plain: same | {letter.upper() for letter in same} for plain, same in letters.items()}


def nfd(value: str) -> str:
    return unicodedata.normalize("NFD", value)


@pytest.fixture
def people(recruiter_profile: RecruiterProfile) -> None:
    for name in (*NGUYEN, *DANG):
        CandidateFactory(owner=recruiter_profile, full_name=name, current_title="Engineer")
    CandidateFactory(owner=recruiter_profile, full_name="Lê Mai", current_title=LITERAL)


def names(term: str) -> set[str]:
    found = Candidate.objects.filter(matches(term, "full_name", "current_title"))
    return set(found.values_list("full_name", flat=True))


@pytest.mark.parametrize("typed", ["NFC", "NFD"])
@pytest.mark.parametrize("stored", ["NFC", "NFD"])
def test_every_vietnamese_letter_finds_its_plain_form_and_back(
    recruiter_profile: RecruiterProfile, stored: Any, typed: Any
) -> None:
    letters = vietnamese_letters()
    assert sum(len(same) for same in letters.values()) == 2 * (12 * 6 + 21)
    Candidate.objects.bulk_create(
        Candidate(owner=recruiter_profile, full_name=unicodedata.normalize(stored, letter))
        for same in letters.values()
        for letter in same
    )

    for same in letters.values():
        expected = {unicodedata.normalize(stored, letter) for letter in same}
        for letter in same:
            assert names(unicodedata.normalize(typed, letter)) == expected, letter


def test_a_tone_typed_after_a_composed_vowel_is_found(people: None) -> None:
    """Some Vietnamese keyboards send ê as one character and its tone as a second one."""
    assert names("Nguyê\u0303n") == NGUYEN
    assert names("Đă\u0323ng") == DANG


@pytest.mark.parametrize(
    "stored",
    ["Kế toán – Thuế", "“Sếp” ‘Tổng’", "Søren", "Łukasz", "Weiß", "Æsa", "김민준", nfd("김민준")],
)
def test_text_is_found_as_it_is_stored(
    people: None, recruiter_profile: RecruiterProfile, stored: str
) -> None:
    CandidateFactory(owner=recruiter_profile, full_name=stored)

    assert names(stored) == {stored}


@pytest.mark.parametrize("term", ["\u0301", "\u0301\u0323"])
def test_a_term_of_bare_accents_matches_only_text_that_contains_it(
    people: None, recruiter_profile: RecruiterProfile, term: str
) -> None:
    """It folds to nothing, and every text contains nothing. As with `icontains`, it is looked
    for literally."""
    assert names(term) == set()
    CandidateFactory(owner=recruiter_profile, full_name=f"x{term}")
    assert names(term) == {f"x{term}"}


@pytest.mark.parametrize("term", ["Nguyen", "nguyễn", "NGUYỄN", nfd("Nguyễn")])
def test_accents_and_case_do_not_matter(people: None, term: str) -> None:
    assert names(term) == NGUYEN


@pytest.mark.parametrize("term", ["Đặng", "dang", "ĐẶNG", nfd("đặng")])
def test_d_with_a_stroke_is_a_d(people: None, term: str) -> None:
    assert names(term) == DANG


def test_a_name_stored_decomposed_is_found(recruiter_profile: RecruiterProfile) -> None:
    stored = nfd("Trần Hữu Phước")
    CandidateFactory(owner=recruiter_profile, full_name=stored)

    for term in ("Phước", nfd("Phước"), "phuoc"):
        assert names(term) == {stored}


@pytest.mark.parametrize("term", ["%", "_", "100% remote_dev", "\uff05", "\uff3f"])
def test_like_wildcards_are_literal(people: None, term: str) -> None:
    # `f_unaccent` turns the full-width signs into the plain ones, so the escape comes after it.
    assert names(term) == {"Lê Mai"}


def test_a_backslash_is_literal(people: None, recruiter_profile: RecruiterProfile) -> None:
    CandidateFactory(owner=recruiter_profile, full_name="CI\\CD")

    assert names("\\") == {"CI\\CD"}
    assert names("ci\\cd") == {"CI\\CD"}


def plan_with_indexes_only(queryset: QuerySet[Any]) -> str:
    with connection.cursor() as cursor:
        cursor.execute("SET LOCAL enable_seqscan = off")
        cursor.execute("SET LOCAL enable_indexscan = off")
    return queryset.order_by().explain()


def test_search_uses_the_index(people: None) -> None:
    by_name = Candidate.objects.filter(matches("Nguyễn", "full_name"))
    by_either = Candidate.objects.filter(matches("Nguyễn", "full_name", "current_title"))
    by_job_title = Job.objects.filter(matches("Kế toán", "title"))
    by_skill = Candidate.objects.filter(skills__overlap=["Go"])

    assert "cand_name_fold_trgm" in plan_with_indexes_only(by_name)
    either = plan_with_indexes_only(by_either)
    assert "cand_name_fold_trgm" in either
    assert "cand_title_fold_trgm" in either
    assert "job_title_fold_trgm" in plan_with_indexes_only(by_job_title)
    assert "candidate_skills_gin" in plan_with_indexes_only(by_skill)


# One request per endpoint: the term has no accents, the stored text has them.

ClientFor = Callable[[User], APIClient]


def found(client: APIClient, url: str, term: str, **params: str) -> list[dict[str, Any]]:
    response = client.get(url, {"search": term, **params})
    assert response.status_code == 200
    rows: list[dict[str, Any]] = response.json()["results"]
    # Postgres stores no NUL and refuses it in a query: it is as if it had not been typed.
    with_nul = client.get(url, {"search": f"\x00{term[:2]}\x00{term[2:]}\x00", **params})
    assert with_nul.status_code == 200
    assert with_nul.json()["results"] == rows
    return rows


@pytest.fixture
def sent(job: Job, recruiter_profile: RecruiterProfile) -> Application:
    """Đặng Thu Hà on `job`, next to someone no search here should return."""
    for name in ("Đặng Thu Hà", "Lê Mai"):
        candidate = CandidateFactory(owner=recruiter_profile, full_name=name, current_title="Kế")
        ApplicationFactory(job=job, recruiter=recruiter_profile, candidate=candidate)
    return Application.objects.get(candidate__full_name="Đặng Thu Hà")


def test_job_applications_search(
    client_for: ClientFor, company_ta: User, job: Job, sent: Application
) -> None:
    rows = found(client_for(company_ta), f"/api/v1/jobs/{job.pk}/applications", "dang")

    assert [row["id"] for row in rows] == [str(sent.pk)]


def test_company_talent_pool_search(
    client_for: ClientFor, company_ta: User, sent: Application
) -> None:
    rows = found(client_for(company_ta), "/api/v1/company/talent-pool", "dang")

    assert [row["full_name"] for row in rows] == ["Đặng Thu Hà"]


def test_company_jobs_search(client_for: ClientFor, company: Company, company_ta: User) -> None:
    for title in ("Kế toán trưởng", "Data Analyst"):
        JobFactory(company=company, created_by=company_ta, title=title)
    client = client_for(company_ta)

    assert [row["title"] for row in found(client, "/api/v1/jobs", "ke toan")] == ["Kế toán trưởng"]
    assert len(found(client, "/api/v1/jobs", "  ")) == 2


def test_marketplace_search(
    client_for: ClientFor, recruiter_user: User, company: Company, settings: Any
) -> None:
    settings.MARKETPLACE_ENABLED = True
    company.name = "Điện Máy Xanh"
    company.save()
    JobFactory(company=company, title="Kế toán trưởng", skills=["Thuế"])
    JobFactory(title="Data Analyst")
    client = client_for(recruiter_user)

    for term in ("ke toan", "dien may", "thue"):
        rows = found(client, "/api/v1/marketplace/jobs", term)
        assert [row["title"] for row in rows] == ["Kế toán trưởng"], term


@pytest.fixture
def staff_client(client_for: ClientFor) -> APIClient:
    return client_for(UserFactory(kind=UserKind.STAFF, is_staff=True))


def test_ops_jobs_search(staff_client: APIClient, company: Company) -> None:
    company.name = "Điện Máy Xanh"
    company.save()
    wanted = JobFactory(company=company, title="Kế toán trưởng")
    JobFactory(title="Data Analyst")

    for term in ("ke toan", "dien may"):
        rows = found(staff_client, "/api/v1/ops/jobs", term, status=JobStatus.ACTIVE)
        assert [row["id"] for row in rows] == [str(wanted.pk)], term


def test_ops_companies_search(staff_client: APIClient) -> None:
    CompanyFactory(name="Điện Máy Xanh")
    CompanyFactory(name="Orbit Labs")

    rows = found(staff_client, "/api/v1/ops/companies", "dien may")

    assert [row["name"] for row in rows] == ["Điện Máy Xanh"]


def test_ops_recruiters_search(staff_client: APIClient) -> None:
    wanted = RecruiterProfileFactory(
        nickname="Săn Đầu Người",
        status=RecruiterStatus.APPROVED,
        user__full_name="Nguyễn Thị Mai",
        user__email="mai@example.com",
    )
    RecruiterProfileFactory(nickname="Orbit", user__full_name="Lê An", user__email="an@example.com")

    for term in ("san dau", "nguyen thi", "MAI@"):
        rows = found(staff_client, "/api/v1/ops/recruiters", term)
        assert [row["id"] for row in rows] == [str(wanted.pk)], term


def test_ops_placements_search(staff_client: APIClient, company: Company) -> None:
    company.name = "Điện Máy Xanh"
    company.save()
    hunter = RecruiterProfileFactory(nickname="Săn Đầu Người")
    other = RecruiterProfileFactory(nickname="Orbit")
    placed = []
    for job, recruiter, name in (
        (JobFactory(company=company, title="Kế toán trưởng"), hunter, "Đặng Thu Hà"),
        (JobFactory(title="Data Analyst"), other, "Lê Mai"),
    ):
        application = ApplicationFactory(
            job=job,
            recruiter=recruiter,
            candidate=CandidateFactory(owner=recruiter, full_name=name),
            stage=Stage.ONBOARDED,
        )
        placed.append(PlacementFactory(application=application))

    for term in ("dang thu", "ke toan", "dien may", "san dau"):
        rows = found(staff_client, "/api/v1/ops/placements", term)
        assert [row["id"] for row in rows] == [str(placed[0].pk)], term
