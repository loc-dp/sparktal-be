from typing import Any

from django.db.models.signals import post_save
from django.dispatch import receiver

from apps.candidates.models import Application
from apps.chat.models import MessageKind
from apps.chat.posting import ensure_candidate_channel, write_message


@receiver(
    post_save,
    sender=Application,
    dispatch_uid="chat.create_channel_for_application",
)
def create_channel_for_application(
    sender: type[Application],
    instance: Application,
    created: bool,
    **kwargs: Any,
) -> None:
    if not created:
        return
    channel, _ = ensure_candidate_channel(instance)
    write_message(
        channel,
        author=None,
        kind=MessageKind.SYSTEM,
        body=(f"{instance.recruiter.nickname} submitted {instance.candidate.full_name}"),
    )
