"""Sparktal staff changing a seat in the Django admin (spec 2026-12-05 §5.3): a move to another
team or a promotion to admin ends every job listing, as it does through `update_member`."""

from typing import Any, cast

import pytest
from django.forms import MultiWidget
from django.test import Client

from apps.accounts.models import User
from apps.companies.models import CompanyMembership, CompanyRole
from apps.jobs.access import can_view_job
from apps.jobs.models import Job, JobStatus, JobViewer
from apps.jobs.tests.conftest import TeamWorld, team_world  # noqa: F401  (team_world: the fixture)
from apps.jobs.tests.factories import JobFactory, add_viewer

pytestmark = [
    pytest.mark.django_db,
    # The company page's URL fields (Django's own admin form) warn about Django 6's https default.
    pytest.mark.filterwarnings("ignore:The default scheme will be changed:DeprecationWarning"),
]


@pytest.fixture
def staff_client(db: None) -> Client:
    User.objects.create_superuser(
        email="staff@sparktal.vn", password="pass-1234-word", full_name="Sparktal Staff"
    )
    client = Client()
    client.login(email="staff@sparktal.vn", password="pass-1234-word")
    return client


def _fields_of(form: Any, data: dict[str, Any]) -> None:
    """What the browser posts for `form`'s fields as the page shows them."""
    for name, field in form.fields.items():
        bound = form[name]
        value = bound.value()
        if value is None or value is False or name == "DELETE":
            continue
        if isinstance(field.widget, MultiWidget):
            for index, part in enumerate(field.widget.decompress(value)):
                if part is not None:
                    data[f"{bound.html_name}_{index}"] = str(part)
        elif isinstance(value, list | tuple):
            data[bound.html_name] = [str(item) for item in value]
        else:
            data[bound.html_name] = str(value)


def change_form(client: Client, url: str) -> dict[str, Any]:
    """Everything the change page at `url` would post unchanged: the main form, and every
    inline with its management data."""
    response = client.get(url)
    assert response.status_code == 200, url
    context = response.context
    data: dict[str, Any] = {}
    _fields_of(context["adminform"].form, data)
    for inline in context["inline_admin_formsets"]:
        formset = inline.formset
        management = formset.management_form
        for name in management.fields:
            data[management.add_prefix(name)] = management[name].value()
        for form in formset.forms:
            _fields_of(form, data)
    return data


def seat_url(member: User) -> str:
    return f"/admin/companies/companymembership/{member.membership.pk}/change/"


def company_url(world: TeamWorld) -> str:
    return f"/admin/companies/company/{world.company.pk}/change/"


def inline_prefix(client: Client, world: TeamWorld, member: User) -> str:
    """The inline form prefix of `member`'s seat on the company page."""
    context = client.get(company_url(world)).context
    for inline in context["inline_admin_formsets"]:
        for form in inline.formset.forms:
            if form.instance.pk == member.membership.pk:
                return str(form.prefix)
    raise AssertionError(f"no inline row for {member.email}")


def post(client: Client, url: str, data: dict[str, Any]) -> None:
    response = client.post(url, data)
    errors = getattr(response, "context", None) and response.context.get("errors")
    assert response.status_code == 302, errors


def listed(member: User) -> int:
    return JobViewer.objects.filter(membership__user=member).count()


@pytest.fixture
def shared(team_world: TeamWorld) -> Job:  # noqa: F811
    """A posted job of team A that also lists hm_b, so team B is one of its teams."""
    job = cast(
        Job,
        JobFactory(
            company=team_world.company,
            created_by=team_world.admin,
            team=team_world.team_a,
            title="Shared",
        ),
    )
    add_viewer(job, team_world.hm_b)
    return job


def _fresh(member: User) -> User:
    return User.objects.select_related("membership").get(pk=member.pk)


def assert_moved_off_every_job(world: TeamWorld, shared: Job) -> None:
    hm = _fresh(world.hm_a)
    assert hm.membership.team_id == world.team_b.pk
    assert listed(hm) == 0
    assert not can_view_job(hm, world.job_a)
    assert not can_view_job(hm, shared)
    # Nobody else lost a row.
    assert listed(world.ta_draft) == 2
    assert listed(world.hm_b) == 2


def assert_promoted(world: TeamWorld) -> None:
    hm = _fresh(world.hm_a)
    assert (hm.membership.role, hm.membership.team_id) == (CompanyRole.ADMIN, None)
    assert listed(hm) == 0
    assert can_view_job(hm, world.job_a)  # by role now


def test_team_move_in_the_membership_admin_drops_every_viewer_row(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
    shared: Job,
) -> None:
    w = team_world
    assert listed(w.hm_a) == 2  # job_a and `shared`
    data = change_form(staff_client, seat_url(w.hm_a))
    data["team"] = str(w.team_b.pk)

    post(staff_client, seat_url(w.hm_a), data)

    assert_moved_off_every_job(w, shared)


def test_promotion_in_the_membership_admin_drops_every_viewer_row(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
    shared: Job,
) -> None:
    w = team_world
    data = change_form(staff_client, seat_url(w.hm_a))
    data["role"] = CompanyRole.ADMIN
    data.pop("team")

    post(staff_client, seat_url(w.hm_a), data)

    assert_promoted(w)


def test_team_move_in_the_company_inline_drops_every_viewer_row(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
    shared: Job,
) -> None:
    w = team_world
    prefix = inline_prefix(staff_client, w, w.hm_a)
    data = change_form(staff_client, company_url(w))
    data[f"{prefix}-team"] = str(w.team_b.pk)

    post(staff_client, company_url(w), data)

    assert_moved_off_every_job(w, shared)


def test_promotion_in_the_company_inline_drops_every_viewer_row(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
    shared: Job,
) -> None:
    w = team_world
    prefix = inline_prefix(staff_client, w, w.hm_a)
    data = change_form(staff_client, company_url(w))
    data[f"{prefix}-role"] = CompanyRole.ADMIN
    data.pop(f"{prefix}-team")

    post(staff_client, company_url(w), data)

    assert_promoted(w)


def test_saving_without_a_team_or_role_change_keeps_the_rows(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
    shared: Job,
) -> None:
    w = team_world
    seat = seat_url(w.ta_draft)
    data = change_form(staff_client, seat)
    data["can_publish"] = "on"
    post(staff_client, seat, data)
    post(staff_client, company_url(w), change_form(staff_client, company_url(w)))

    assert CompanyMembership.objects.get(pk=w.ta_draft.membership.pk).can_publish
    for member in (w.ta_publish, w.ta_draft, w.hm_a):
        assert listed(member) == 2, member.email  # job_a and `shared`
    assert listed(w.hm_b) == 2  # job_b and `shared`


def test_a_staff_move_brings_private_drafts_along(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
) -> None:
    """The rest of a company admin's move follows a staff move too (`seat_changed`)."""
    w = team_world
    draft = JobFactory(
        company=w.company, created_by=w.ta_draft, status=JobStatus.DRAFT, title="Draft"
    )
    data = change_form(staff_client, seat_url(w.ta_draft))
    data["team"] = str(w.team_b.pk)

    post(staff_client, seat_url(w.ta_draft), data)

    assert list(draft.teams.all()) == [w.team_b]
    assert list(draft.viewers.values_list("membership__user__email", flat=True)) == [
        w.ta_draft.email
    ]


def test_an_admin_with_a_team_is_a_form_error_not_a_crash(
    staff_client: Client,
    team_world: TeamWorld,  # noqa: F811
) -> None:
    """The `membership_team_matches_role` check runs as form validation."""
    w = team_world
    data = change_form(staff_client, seat_url(w.hm_a))
    data["role"] = CompanyRole.ADMIN  # the team stays set

    response = staff_client.post(seat_url(w.hm_a), data)

    assert response.status_code == 200
    assert response.context["errors"]
    assert _fresh(w.hm_a).membership.role == CompanyRole.HIRING_MANAGER
    assert listed(w.hm_a) == 1
