from argparse import ArgumentParser
from typing import Any

from django.core.management.base import BaseCommand

from apps.companies.images import IMAGE_LIMITS, fits_limits, shrink_to_webp, store_image
from apps.companies.models import Company


class Command(BaseCommand):
    help = (
        "Convert every stored company logo and banner that is not WebP yet, or is WebP but larger "
        "than the limits: new .webp object, field saved, old object deleted. Safe to run twice."
    )

    def add_arguments(self, parser: ArgumentParser) -> None:
        parser.add_argument(
            "--dry-run", action="store_true", help="Count what would change; change nothing."
        )

    def handle(self, *args: Any, **options: Any) -> None:
        dry_run: bool = options["dry_run"]
        converted = skipped = failed = 0
        for company in Company.objects.order_by("pk").iterator():
            for kind in IMAGE_LIMITS:
                field = getattr(company, kind)
                if not field:
                    continue
                try:
                    with field.storage.open(field.name, "rb") as source:
                        # A WebP that already fits stays; one uploaded oversized is shrunk.
                        if field.name.lower().endswith(".webp") and fits_limits(source, kind):
                            skipped += 1
                            continue
                        result = shrink_to_webp(source, kind)
                    if not dry_run:
                        store_image(company, kind, result)
                except Exception as exc:  # one bad file must not stop the rest
                    failed += 1
                    self.stderr.write(f"{company.pk} {kind} {field.name}: {exc}")
                else:
                    converted += 1
        prefix = "dry run: " if dry_run else ""
        self.stdout.write(f"{prefix}converted {converted}, skipped {skipped}, failed {failed}")
