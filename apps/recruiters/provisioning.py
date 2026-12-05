"""Opening a headhunter account (spec: Sparktal staff create it in one step, in the Django admin).

The headhunter does not sign up and wait for review: Sparktal creates the account and the profile,
already approved, and the caller sends the invite so the person can set a password. The caller
sends it inside the same transaction, so an email that cannot be sent leaves nothing behind.
"""

from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.models import User, UserKind
from apps.companies.members import EMAIL_TAKEN
from apps.recruiters.models import RecruiterProfile, RecruiterStatus
from apps.recruiters.serializers import NICKNAME_TAKEN, clean_nickname, nickname_is_free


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
