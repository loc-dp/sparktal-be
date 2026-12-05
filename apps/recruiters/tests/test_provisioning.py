import pytest
from rest_framework.exceptions import ValidationError

from apps.accounts.models import User, UserKind
from apps.accounts.tests.factories import UserFactory
from apps.companies.members import EMAIL_TAKEN
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.provisioning import provision_recruiter
from apps.recruiters.serializers import NICKNAME_TAKEN
from apps.recruiters.tests.factories import RecruiterProfileFactory

pytestmark = pytest.mark.django_db


@pytest.fixture
def staff(db: None) -> User:
    return User.objects.create_user(
        email="staff@sparktal.vn",
        password="pass-1234-word",
        full_name="Sparktal Staff",
        kind=UserKind.STAFF,
        is_staff=True,
    )


def provision(staff: User, **overrides: str) -> RecruiterProfile:
    fields = {"email": "linh@example.com", "full_name": "Linh Pham", "nickname": "Linh P"}
    return provision_recruiter(**{**fields, **overrides}, by=staff)


def test_creates_an_approved_recruiter_without_a_password(staff: User) -> None:
    profile = provision(staff, phone="+84901234567")

    user = profile.user
    assert user.email == "linh@example.com"
    assert user.full_name == "Linh Pham"
    assert user.kind == UserKind.RECRUITER
    assert not user.has_usable_password()
    assert profile.nickname == "Linh P"
    assert str(profile.phone) == "+84901234567"
    assert profile.status == RecruiterStatus.APPROVED
    assert profile.reviewed_by == staff
    assert profile.reviewed_at is not None
    assert profile.submitted_at == profile.reviewed_at
    assert profile.agreed_terms_at is None


def test_email_of_any_account_is_refused(staff: User) -> None:
    UserFactory(email="company@example.com", kind=UserKind.COMPANY)
    UserFactory(email="gone@example.com", kind=UserKind.COMPANY, is_active=False)
    UserFactory(email="Mixed@Example.com", kind=UserKind.RECRUITER)

    for email in ("company@example.com", "gone@example.com", "mixed@example.COM"):
        with pytest.raises(ValidationError) as caught:
            provision(staff, email=email)
        assert caught.value.detail == {"email": [EMAIL_TAKEN]}


def test_nickname_taken_ignores_case(staff: User) -> None:
    RecruiterProfileFactory(nickname="Linh P")

    with pytest.raises(ValidationError) as caught:
        provision(staff, nickname="  linh   p ")

    assert caught.value.detail == {"nickname": [NICKNAME_TAKEN]}


def test_a_nickname_that_breaks_the_rules_is_refused_on_its_field(staff: User) -> None:
    with pytest.raises(ValidationError) as caught:
        provision(staff, nickname="no_underscores")

    assert list(caught.value.detail) == ["nickname"]


def test_refusal_leaves_no_user(staff: User) -> None:
    RecruiterProfileFactory(nickname="Linh P")
    before = User.objects.count()

    with pytest.raises(ValidationError):
        provision(staff)

    assert User.objects.count() == before
    assert not User.objects.filter(email="linh@example.com").exists()
