"""Database time of the company's job list and home on a large account (PERF-12).

Not collected by `pytest`, since the name is not `test_*.py`. Run it by path, with nothing else
running:

    uv run pytest apps/jobs/tests/bench_list_endpoints.py -q -s -n0
"""

import time
from collections.abc import Callable
from typing import Any

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.candidates.models import Application, Candidate, Stage
from apps.candidates.tests.factories import ApplicationFactory, CandidateFactory
from apps.companies.models import Company
from apps.jobs.models import Job, JobAssignment
from apps.jobs.tests.factories import JobFactory
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db

JOBS = 500
APPLICATIONS_PER_JOB = 20
RECRUITERS = 20
RECRUITERS_PER_JOB = 2
RUNS = 3
URLS = ("/api/v1/jobs?page_size=25", "/api/v1/company/home")


def seed(company: Company, creator: User) -> None:
    """ACTIVE jobs with two headhunters each, and their CVs spread over every stage."""
    office = company.offices.get()
    recruiters = RecruiterProfileFactory.create_batch(RECRUITERS)
    jobs = Job.objects.bulk_create(
        [JobFactory.build(company=company, office=office, created_by=creator) for _ in range(JOBS)]
    )
    teams = [
        [recruiters[(j + n) % RECRUITERS] for n in range(RECRUITERS_PER_JOB)] for j in range(JOBS)
    ]
    JobAssignment.objects.bulk_create(
        [
            JobAssignment(job=job, recruiter=recruiter)
            for job, team in zip(jobs, teams, strict=True)
            for recruiter in team
        ]
    )
    rows = [
        (job, team[n % RECRUITERS_PER_JOB])
        for job, team in zip(jobs, teams, strict=True)
        for n in range(APPLICATIONS_PER_JOB)
    ]
    candidates = Candidate.objects.bulk_create(
        [CandidateFactory.build(owner=recruiter) for _, recruiter in rows], batch_size=1000
    )
    stages = list(Stage)
    Application.objects.bulk_create(
        [
            ApplicationFactory.build(
                job=job,
                candidate=candidate,
                recruiter=recruiter,
                stage=stages[n % len(stages)],
                cv_file="cvs/bench.pdf",  # a name, so no file is written
            )
            for n, ((job, recruiter), candidate) in enumerate(zip(rows, candidates, strict=True))
        ],
        batch_size=1000,
    )
    # Autovacuum never sees uncommitted rows: without this the plans are those of empty tables.
    with connection.cursor() as cursor:
        cursor.execute("ANALYZE")


def timed_get(client: APIClient, url: str) -> tuple[float, int, tuple[float, str]]:
    """One request: seconds in the database, number of queries, slowest (seconds, statement)."""
    statements: list[tuple[float, str]] = []

    # CaptureQueriesContext rounds to the millisecond, too coarse to add up, so time them here.
    def clock(execute: Callable[..., Any], sql: str, params: Any, many: bool, context: Any) -> Any:
        start = time.perf_counter()
        try:
            return execute(sql, params, many, context)
        finally:
            statements.append((time.perf_counter() - start, sql))

    with CaptureQueriesContext(connection) as captured, connection.execute_wrapper(clock):
        response = client.get(url)

    assert response.status_code == 200
    return sum(seconds for seconds, _ in statements), len(captured), max(statements)


def test_bench_list_endpoints(
    company: Company, company_admin: User, client_for: Callable[[User], APIClient]
) -> None:
    seed(company, company_admin)
    client = client_for(company_admin)

    for url in URLS:
        runs = sorted(timed_get(client, url) for _ in range(RUNS))
        total, queries, (slowest, sql) = runs[RUNS // 2]  # the median run
        print(f"\n{url}")
        print(f"  median DB time {total * 1000:.1f} ms in {queries} queries")
        print(f"  all runs: {', '.join(f'{run[0] * 1000:.1f} ms' for run in runs)}")
        print(f"  slowest statement of the median run, {slowest * 1000:.1f} ms:\n  {sql}")
