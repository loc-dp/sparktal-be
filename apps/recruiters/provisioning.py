"""Opening a headhunter account: Sparktal staff create it in one step, in the Django admin or
through the ops endpoint (`apps.ops.api.OpsRecruiterListCreateView`).

The headhunter does not sign up and wait for review: Sparktal creates the account and the profile,
already approved. `create_recruiter_with_invite` sends the invite so the person can set a password,
inside the same savepoint, so an email that cannot be sent leaves nothing behind.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.invites import InviteError, send_password_invite
from apps.accounts.models import User, UserKind
from apps.companies.members import EMAIL_TAKEN
from apps.companies.provisioning import SPARKTAL_INVITER
from apps.core.errors import coded
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.serializers import NICKNAME_TAKEN, clean_nickname, nickname_is_free

INVITE_FAILED = coded(
    "The invite email could not be sent. Nothing was created.", "recruiter_invite_failed"
)


class InviteFailed(Exception):
    """The invite email could not be sent, so the account was not kept."""


@transaction.atomic
def provision_recruiter(
    *, email: str, full_name: str, nickname: str, phone: str = "", by: User
) -> RecruiterProfile:
    """The account (kind RECRUITER, no usable password) and its profile, already approved.

    Sends no email. Raises rest_framework ValidationError keyed by field. An email any account
    already uses, active or not and of any kind, is refused; so is a nickname in use in any case.
    """
    try:
        cleaned_nickname = clean_nickname(nickname)
    except ValidationError as exc:
        raise ValidationError({"nickname": exc.detail}) from exc
    email_taken = ValidationError({"email": [EMAIL_TAKEN]})
    nickname_taken = ValidationError({"nickname": [NICKNAME_TAKEN]})
    address = User.objects.normalize_email(email.strip())
    if User.objects.filter(email__iexact=address).exists():
        raise email_taken
    if not nickname_is_free(cleaned_nickname):
        raise nickname_taken
    try:
        with transaction.atomic():
            user = User.objects.create_user(
                email=address,
                password=None,
                full_name=full_name.strip(),
                kind=UserKind.RECRUITER,
            )
    except IntegrityError as exc:  # lost a race for the same address
        raise email_taken from exc
    now = timezone.now()
    try:
        with transaction.atomic():
            return RecruiterProfile.objects.create(
                user=user,
                nickname=cleaned_nickname,
                phone=phone,
                status=RecruiterStatus.APPROVED,
                reviewed_by=by,
                reviewed_at=now,
                submitted_at=now,
                agreed_terms_at=None,
            )
    except IntegrityError as exc:  # lost a race for the same nickname
        raise nickname_taken from exc


def create_recruiter_with_invite(
    *, email: str, full_name: str, nickname: str, phone: str = "", by: User
) -> RecruiterProfile:
    """`provision_recruiter` and the password invite, in one savepoint.

    An invite that cannot be sent rolls the account back and raises `InviteFailed`. Field
    problems raise rest_framework ValidationError keyed by field, as `provision_recruiter` does.
    """
    try:
        with transaction.atomic():
            profile = provision_recruiter(
                email=email, full_name=full_name, nickname=nickname, phone=phone, by=by
            )
            send_password_invite(email, role_label="Headhunter", invited_by=SPARKTAL_INVITER)
    except InviteError as exc:
        raise InviteFailed(INVITE_FAILED) from exc
    return profile
