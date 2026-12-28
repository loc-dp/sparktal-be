"""Serializer fields shared by the apps."""

from phonenumber_field.phonenumber import to_python
from rest_framework import serializers

from apps.core.errors import PHONE_INVALID


def validate_phone(value: str) -> None:
    number = to_python(value)
    if number and not number.is_valid():
        raise serializers.ValidationError(PHONE_INVALID)


class PhoneField(serializers.CharField):
    """A number the model's phone field accepts, refused with our own sentence.

    Declare it for every phone a client sends: the field a `ModelSerializer` builds runs the
    model's validator, whose sentence `error_messages` cannot replace.
    """

    default_error_messages = {"invalid": PHONE_INVALID}  # noqa: RUF012
    default_validators = [validate_phone]  # noqa: RUF012
