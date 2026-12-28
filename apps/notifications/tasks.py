"""The socket push of stored notifications, the two daily scans (offers about to lapse and
placements about to leave their cam kết), and the daily purge of old rows.

Both scans are idempotent by dedupe key, so a second run the same day, or a retry, tells nobody
twice.
"""

import logging
from datetime import timedelta

from celery import shared_task
from django.conf import settings
from django.db.models import F
from django.db.models.lookups import LessThanOrEqual
from django.utils import timezone

from apps.candidates.models import Application, Stage
from apps.core.purge import delete_in_batches, purge_deadline
from apps.hiring.models import Placement
from apps.hiring.placements import PlacementStatus, filter_by_status
from apps.notifications.emitters import emit_guarantee_ending, emit_offer_expiring
from apps.notifications.models import Notification
from apps.notifications.services import push_stored

logger = logging.getLogger(__name__)

OFFER_WARNING_DAYS = 2
# An offer whose deadline passed longer ago than this is not news any more. The bound keeps the
# first run after a deploy from telling about every old offer left at Offer.
OFFER_LAPSED_DAYS = 14
GUARANTEE_WARNING_DAYS = 7


@shared_task(name="notifications.push")
def push_notifications(notification_ids: list[str]) -> int:
    """Push stored rows to their owners' sockets, on the `io` worker."""
    return push_stored(notification_ids)


@shared_task(name="notifications.scan_offer_expiring")
def scan_offer_expiring() -> int:
    """Tell the company about offers that lapse within 2 days, or lapsed in the last 14.
    `expires_on` stays stored after an application leaves Offer, so the stage is part of the
    filter."""
    today = timezone.localdate()
    offers = Application.objects.filter(
        stage=Stage.OFFER,
        offer_expires_on__gte=today - timedelta(days=OFFER_LAPSED_DAYS),
        offer_expires_on__lte=today + timedelta(days=OFFER_WARNING_DAYS),
        job__deleted_at__isnull=True,
    ).select_related("job", "candidate", "recruiter")
    count = 0
    for application in offers:
        if application.offer_expires_on is not None:
            emit_offer_expiring(application, application.offer_expires_on)
            count += 1
    return count


@shared_task(name="notifications.scan_guarantee_ending")
def scan_guarantee_ending() -> int:
    """Tell both sides about placements whose cam kết ends within 7 days."""
    today = timezone.localdate()
    placements = filter_by_status(
        Placement.objects.filter(application__job__deleted_at__isnull=True),
        PlacementStatus.IN_GUARANTEE,
        today,
    ).filter(LessThanOrEqual(F("ends_on"), today + timedelta(days=GUARANTEE_WARNING_DAYS)))
    count = 0
    for placement in placements.select_related(
        "application__job", "application__candidate", "application__recruiter__user"
    ):
        emit_guarantee_ending(placement, placement.ends_on)  # type: ignore[attr-defined]
        count += 1
    return count


@shared_task(name="notifications.purge_old_notifications")
def purge_old_notifications() -> int:
    """Delete the rows read more than NOTIFICATION_READ_RETENTION_DAYS ago, and those created more
    than NOTIFICATION_RETENTION_DAYS ago, read or not.

    A deleted row frees its `dedupe_key`, and no old event can take it again: both scans above
    stop looking at an event within weeks of first telling it, and every other key names something
    that happens once.
    """
    now = timezone.now()
    read_before = now - timedelta(days=settings.NOTIFICATION_READ_RETENTION_DAYS)
    created_before = now - timedelta(days=settings.NOTIFICATION_RETENTION_DAYS)
    deadline = purge_deadline()
    return sum(
        delete_in_batches(Notification.objects.filter(**past), deadline=deadline)
        for past in ({"created_at__lt": created_before}, {"read_at__lt": read_before})
    )
