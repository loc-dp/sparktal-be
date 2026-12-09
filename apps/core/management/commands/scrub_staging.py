from typing import Any

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError

from apps.core.staging_scrub import scrub


class Command(BaseCommand):
    help = "Staging only: rewrite every personal field of a production copy (see staging_scrub)."

    def handle(self, *args: Any, **options: Any) -> None:
        if not settings.STAGING_SCRUB_ALLOWED:
            raise CommandError("scrub_staging only runs where STAGING_SCRUB_ALLOWED=true")
        if not settings.STAGING_KEEP_EMAILS:
            raise CommandError("STAGING_KEEP_EMAILS is empty: nobody could sign in to staging")
        if not settings.STAGING_STAFF_PASSWORD:
            raise CommandError("STAGING_STAFF_PASSWORD is empty")
        report = scrub(set(settings.STAGING_KEEP_EMAILS), settings.STAGING_STAFF_PASSWORD)
        self.stdout.write(f"scrub_staging: {report}")
