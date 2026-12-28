import csv
import io
import logging
import shutil
import tempfile
import zipfile
from zoneinfo import ZoneInfo

from celery import shared_task
from django.core.files import File
from django.db import transaction
from django.db.models import Q
from django.db.models.functions import Coalesce
from django.utils import timezone
from django.utils.text import slugify

from apps.candidates.models import Application, Stage
from apps.core.files import staged_file
from apps.exports.constants import EXPORT_STALE_AFTER, EXPORT_TTL, MAX_EXPORT_FILES
from apps.exports.models import CvExport, CvExportStatus
from apps.exports.naming import unique_entry_names

logger = logging.getLogger(__name__)

# Stored on a reaped export. The frontend translates it by this exact text.
DID_NOT_FINISH = "The export did not finish. Please try again."
MANIFEST_NAME = "candidates.csv"
MANIFEST_HEADER = [
    "No.",
    "Candidate",
    "Current title",
    "Stage",
    "Recruiter",
    "Submitted at",
    "File name",
]
HCM = ZoneInfo("Asia/Ho_Chi_Minh")
COPY_CHUNK = 256 * 1024
FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")


def csv_safe(value: object) -> object:
    """Prefix a leading quote so a spreadsheet shows formula-like text instead of running it."""
    if isinstance(value, str) and value.startswith(FORMULA_PREFIXES):
        return f"'{value}"
    return value


class MissingCvError(RuntimeError):
    """An application points to a CV blob the storage backend no longer has."""


def applications_for(export: CvExport) -> list[Application]:
    queryset = Application.objects.filter(job_id=export.job_id).select_related(
        "candidate", "recruiter"
    )
    if export.application_ids:
        queryset = queryset.filter(id__in=export.application_ids)
    else:
        queryset = queryset.exclude(stage=Stage.REJECTED)
    return list(queryset.order_by("-submitted_at")[:MAX_EXPORT_FILES])


def manifest_csv(applications: list[Application], names: list[str]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.writer(buffer)
    writer.writerow(MANIFEST_HEADER)
    for index, (application, name) in enumerate(zip(applications, names, strict=True), start=1):
        writer.writerow(
            [
                csv_safe(index),
                csv_safe(application.candidate.full_name),
                csv_safe(application.candidate.current_title),
                csv_safe(application.get_stage_display()),
                csv_safe(application.recruiter.nickname),
                csv_safe(application.submitted_at.astimezone(HCM).strftime("%d/%m/%Y %H:%M")),
                csv_safe(name),
            ]
        )
    return buffer.getvalue().encode("utf-8-sig")


def copy_cv_into(archive: zipfile.ZipFile, application: Application, name: str) -> None:
    """Stream one CV through Django storage so local and object storage behave alike."""
    if not application.cv_file:
        raise MissingCvError(f"CV file is missing for {application.candidate.full_name}.")
    try:
        source = application.cv_file.open("rb")
    except (FileNotFoundError, OSError) as exc:
        raise MissingCvError(
            f"CV file is missing for {application.candidate.full_name} ({application.cv_filename})."
        ) from exc

    info = zipfile.ZipInfo(name, date_time=application.submitted_at.astimezone(HCM).timetuple()[:6])
    info.compress_type = zipfile.ZIP_DEFLATED
    with source, archive.open(info, "w") as target:
        shutil.copyfileobj(source, target, COPY_CHUNK)


def zip_filename(export: CvExport) -> str:
    stamp = export.created_at.astimezone(HCM).strftime("%Y%m%d-%H%M")
    return f"{slugify(export.job.title) or 'cv'}-cvs-{stamp}.zip"


@shared_task(name="exports.build_cv_export")
def build_cv_export(export_id: str) -> str:
    claimed = CvExport.objects.filter(pk=export_id, status=CvExportStatus.QUEUED).update(
        status=CvExportStatus.RUNNING, started_at=timezone.now()
    )
    if not claimed:
        existing = CvExport.objects.filter(pk=export_id).values_list("status", flat=True).first()
        if existing is None:
            logger.warning("CV export %s no longer exists", export_id)
            return ""
        logger.info("CV export %s already claimed or finished (%s); skipping", export_id, existing)
        return existing
    export = CvExport.objects.select_related("job").get(pk=export_id)
    try:
        applications = applications_for(export)
        if not applications:
            export.mark_failed("There are no applicants to export for this job.")
        else:
            names = unique_entry_names(applications)
            with tempfile.NamedTemporaryFile(suffix=".zip") as tmp:
                with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                    for application, name in zip(applications, names, strict=True):
                        copy_cv_into(archive, application, name)
                    archive.writestr(MANIFEST_NAME, manifest_csv(applications, names))
                tmp.flush()
                tmp.seek(0)
                # The ZIP stays only if the row takes it.
                with staged_file(export, "file", zip_filename(export), File(tmp)) as staged:
                    export.file = staged.name
                    if export.mark_done(file_count=len(applications)):
                        staged.keep()
                    else:
                        logger.warning(
                            "CV export %s was given up or deleted while being built", export_id
                        )
    except MissingCvError as exc:
        export.mark_failed(str(exc))
    except Exception as exc:
        logger.exception("CV export %s failed", export_id)
        export.mark_failed(f"The export could not be built ({exc.__class__.__name__}).")
    # Read back: the reaper may have settled the row while it was being built.
    return CvExport.objects.filter(pk=export_id).values_list("status", flat=True).first() or ""


@shared_task(name="exports.fail_stale_cv_exports")
def fail_stale_cv_exports() -> int:
    """Fail the exports left RUNNING by a worker that died or hit its time limit. One conditional
    update, so an export that finishes at the same moment keeps its own result."""
    now = timezone.now()
    return (
        CvExport.objects.alias(claimed_at=Coalesce("started_at", "created_at"))
        .filter(status=CvExportStatus.RUNNING, claimed_at__lt=now - EXPORT_STALE_AFTER)
        .update(
            status=CvExportStatus.FAILED,
            error=DID_NOT_FINISH,
            finished_at=now,
            # So the hourly purge removes the row a day later, as it removed one left running.
            expires_at=now + EXPORT_TTL,
        )
    )


@shared_task(name="exports.purge_expired_cv_exports")
def purge_expired_cv_exports() -> int:
    """Delete expired exports and stale queued/running rows with their blobs."""
    now = timezone.now()
    day_ago = now - EXPORT_TTL
    stale = CvExport.objects.filter(
        Q(expires_at__lt=now)
        | Q(
            status__in=[CvExportStatus.QUEUED, CvExportStatus.RUNNING],
            created_at__lt=day_ago,
        )
        # Older code failed an export without `expires_at`.
        | Q(status=CvExportStatus.FAILED, finished_at__lt=day_ago)
    )
    removed = 0
    for pk in list(stale.values_list("pk", flat=True)):
        with transaction.atomic():
            # Read again under a lock: a build may have finished since, and its ZIP is new.
            export = stale.select_for_update().filter(pk=pk).first()
            if export is None:
                continue
            storage, file_name = export.file.storage, export.file.name
            export.delete()
        if file_name:
            storage.delete(file_name)
        removed += 1
    return removed
