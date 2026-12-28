import uuid
from typing import Any, cast

from django.core.exceptions import ValidationError as DjangoValidationError
from django.core.files.base import ContentFile
from django.db import IntegrityError, transaction
from django.db.models import Count, Q, QuerySet
from django.http import FileResponse, Http404
from django.shortcuts import get_object_or_404
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiParameter, extend_schema, extend_schema_view
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.generics import (
    ListAPIView,
    ListCreateAPIView,
    RetrieveAPIView,
    RetrieveUpdateDestroyAPIView,
)
from rest_framework.parsers import MultiPartParser
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.serializers import BaseSerializer
from rest_framework.views import APIView

from apps.accounts.models import User
from apps.candidates.duplicates import (
    DEFAULT_WINDOW_MONTHS,
    HASH_FIELDS,
    find_duplicate,
    identity_hashes,
    lock_company_candidate_hashes,
)
from apps.candidates.models import Application, Candidate, CvParse, CvParseStatus, Stage
from apps.candidates.search import parse_boolean
from apps.candidates.serializers import (
    ApplicationListSerializer,
    CandidateCvSerializer,
    CandidateMatchSerializer,
    CandidateSerializer,
    CandidateWriteSerializer,
    CvParseCreateSerializer,
    CvParseSerializer,
    DuplicateCheckResultSerializer,
    DuplicateCheckSerializer,
    RecruiterSubmissionSerializer,
    SubmissionCreateSerializer,
    SubmissionNotesSerializer,
    SubmissionResultSerializer,
)
from apps.candidates.tasks import parse_cv
from apps.core.errors import coded
from apps.core.http import content_disposition
from apps.core.pagination import DefaultPagination
from apps.core.throttling import WriteScopedThrottleMixin
from apps.hiring.serializers import SubmissionDetailSerializer
from apps.jobs.access import (
    can_submit_to_job,
    can_view_job,
    is_assigned,
    jobs_offered_to,
    jobs_open_to,
    jobs_visible_to,
)
from apps.jobs.models import Job, JobStatus
from apps.notifications.emitters import emit_duplicate, emit_new_cv
from apps.recruiters.access import IsApprovedRecruiter, approved_recruiter
from apps.recruiters.models import RecruiterProfile

NOT_JOINED = coded(
    "Join this job from the marketplace before you submit a candidate.", "not_joined"
)
NOT_OPEN = coded("This job is no longer open for submissions.", "job_not_open")
NOT_ASSIGNED = coded("You are no longer assigned to this job.", "not_assigned")
ALREADY_SUBMITTED = coded(
    "You have already submitted this candidate to this job.", "already_submitted"
)
NO_CV = coded(
    "Attach a CV, or upload one to this candidate in your talent pool first.", "cv_required"
)
NOTES_LOCKED = coded("This candidate's notes can no longer be changed.", "notes_locked")
NOTES_JOB_CLOSED = coded(
    "This job is closed, so the notes can no longer be changed.", "notes_job_closed"
)


class SubmissionConflict(APIException):
    status_code = status.HTTP_409_CONFLICT
    default_detail = ALREADY_SUBMITTED
    default_code = "already_submitted"


def submission_target(request: Request, job_id: Any) -> tuple[RecruiterProfile, Job]:
    recruiter = approved_recruiter(cast(User, request.user))
    job = Job.objects.filter(pk=job_id).select_related("company").first()
    if recruiter is None or job is None:
        raise Http404
    if jobs_open_to(recruiter).filter(pk=job.pk).exists():
        # They can see it even once it closed, was deleted or lost its bounty, or after they were
        # removed (their own CVs keep it in their list): refuse with 403 rather than pretend it
        # is gone.
        if can_submit_to_job(recruiter, job):
            return recruiter, job
        raise PermissionDenied(NOT_OPEN if is_assigned(recruiter, job) else NOT_ASSIGNED)
    if jobs_offered_to(recruiter).filter(pk=job.pk).exists():
        raise PermissionDenied(NOT_JOINED)
    # Not theirs and not offered to them (not live, or direct-only to somebody else): it does
    # not exist as far as this recruiter can tell.
    raise Http404


def candidate_or_404(recruiter: RecruiterProfile, candidate_id: Any) -> Candidate:
    candidate = Candidate.objects.filter(pk=candidate_id, owner=recruiter).first()
    if candidate is None:
        raise Http404
    return candidate


@extend_schema_view(
    post=extend_schema(
        tags=["submissions"],
        operation_id="jobs_submissions_check_create",
        request=DuplicateCheckSerializer,
        responses=DuplicateCheckResultSerializer,
    )
)
class SubmissionCheckView(APIView):
    permission_classes = (IsApprovedRecruiter,)

    def post(self, request: Request, job_id: Any) -> Response:
        recruiter, job = submission_target(request, job_id)
        payload = DuplicateCheckSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        candidate = candidate_or_404(recruiter, payload.validated_data["candidate_id"])
        match = find_duplicate(job.company, candidate)
        return Response(
            DuplicateCheckResultSerializer(
                {
                    "duplicate": match is not None,
                    "first_submitted_at": match.submitted_at if match else None,
                    "window_months": DEFAULT_WINDOW_MONTHS,
                }
            ).data
        )


@extend_schema_view(
    post=extend_schema(
        tags=["submissions"],
        operation_id="jobs_submissions_create",
        request={"multipart/form-data": SubmissionCreateSerializer},
        responses={201: SubmissionResultSerializer},
    )
)
class SubmissionCreateView(APIView):
    permission_classes = (IsApprovedRecruiter,)
    parser_classes = (MultiPartParser,)
    throttle_scope = "cv_submission"

    def post(self, request: Request, job_id: Any) -> Response:
        recruiter, job = submission_target(request, job_id)
        payload = SubmissionCreateSerializer(data=request.data)
        payload.is_valid(raise_exception=True)
        data = payload.validated_data
        candidate = candidate_or_404(recruiter, data["candidate_id"])
        if Application.objects.filter(job=job, candidate=candidate).exists():
            raise SubmissionConflict()
        upload = data.get("cv_file")
        if upload is None and not candidate.cv_file:
            raise ValidationError({"cv_file": [NO_CV]})
        filename = (upload.name if upload is not None else candidate.cv_filename) or "cv.pdf"
        pool_bytes: bytes | None = None
        if upload is None:
            with candidate.cv_file.open("rb") as handle:
                pool_bytes = handle.read()
        application = Application(
            job=job,
            candidate=candidate,
            recruiter=recruiter,
            stage=Stage.NEW,
            reason_for_leaving=data["reason_for_leaving"],
            motivation=data["motivation"],
            other_notes=data["other_notes"],
            consultant_note=data["consultant_note"],
            cv_filename=filename,
        )
        saved_blob_name = ""
        try:
            with transaction.atomic():
                lock_company_candidate_hashes(job.company_id, candidate)
                if Application.objects.filter(job=job, candidate=candidate).exists():
                    raise SubmissionConflict()
                match = find_duplicate(job.company, candidate)
                application.is_duplicate = match is not None
                application.duplicate_of = match
                if upload is not None:
                    application.cv_file.save(filename, upload, save=False)
                else:
                    assert pool_bytes is not None
                    application.cv_file.save(filename, ContentFile(pool_bytes), save=False)
                saved_blob_name = application.cv_file.name or ""
                application.save()
                emit_new_cv(application)
                if application.is_duplicate:
                    emit_duplicate(application)
        except IntegrityError as error:
            if saved_blob_name:
                application.cv_file.storage.delete(saved_blob_name)
            raise SubmissionConflict() from error
        except Exception:
            if saved_blob_name:
                application.cv_file.storage.delete(saved_blob_name)
            raise
        return Response(
            SubmissionResultSerializer(
                {
                    "application_id": application.pk,
                    "is_duplicate": application.is_duplicate,
                }
            ).data,
            status=status.HTTP_201_CREATED,
        )


def my_submissions(request: Request) -> QuerySet[Application]:
    """Only the caller's own submissions; anyone else's reads as 404, not 403."""
    recruiter = approved_recruiter(cast(User, request.user))
    return Application.objects.filter(recruiter=recruiter).select_related(
        "job", "job__company", "candidate", "duplicate_of"
    )


@extend_schema_view(
    get=extend_schema(
        tags=["submissions"],
        operation_id="recruiters_submissions_list",
        parameters=[
            OpenApiParameter("job", OpenApiTypes.UUID),
            OpenApiParameter("candidate", OpenApiTypes.UUID),
            OpenApiParameter("stage", OpenApiTypes.STR, enum=[value for value, _ in Stage.choices]),
        ],
    )
)
class RecruiterSubmissionListView(ListAPIView[Application]):
    serializer_class = RecruiterSubmissionSerializer
    permission_classes = (IsApprovedRecruiter,)

    def get_queryset(self) -> QuerySet[Application]:
        queryset = my_submissions(self.request)
        job_id = self.request.query_params.get("job")
        if job_id:
            try:
                queryset = queryset.filter(job_id=uuid.UUID(job_id))
            except ValueError as error:
                raise ValidationError(
                    {"job": ["Not a valid job id."]}, code="invalid_request"
                ) from error
        candidate_id = self.request.query_params.get("candidate")
        if candidate_id:
            try:
                queryset = queryset.filter(candidate_id=uuid.UUID(candidate_id))
            except ValueError as error:
                raise ValidationError(
                    {"candidate": ["Not a valid candidate id."]}, code="invalid_request"
                ) from error
        stage = self.request.query_params.get("stage")
        if stage:
            if stage not in Stage.values:
                raise ValidationError(
                    {"stage": [f"Unknown stage '{stage}'."]}, code="invalid_request"
                )
            queryset = queryset.filter(stage=stage)
        return queryset.order_by("-submitted_at", "-id")


class NotesRefused(APIException):
    status_code = status.HTTP_400_BAD_REQUEST
    default_code = "notes_refused"


@extend_schema_view(
    get=extend_schema(tags=["submissions"], operation_id="recruiters_submissions_retrieve"),
    patch=extend_schema(
        tags=["submissions"],
        operation_id="recruiters_submissions_partial_update",
        request=SubmissionNotesSerializer,
        responses={200: SubmissionDetailSerializer},
    ),
)
class RecruiterSubmissionDetailView(RetrieveAPIView[Application]):
    serializer_class = SubmissionDetailSerializer
    permission_classes = (IsApprovedRecruiter,)
    http_method_names = ("get", "patch", "head", "options")
    queryset = Application.objects.none()

    def get_queryset(self) -> QuerySet[Application]:
        return (
            my_submissions(self.request).select_related("placement").prefetch_related("interviews")
        )

    def patch(self, request: Request, pk: Any) -> Response:
        """Edit the notes of a CV already sent, while the candidate and the job are still live.

        Whoever was removed from the job may still edit: the CV is theirs. The row is locked so
        a stage change or a closing job cannot slip in between the checks and the write.
        """
        with transaction.atomic():
            application = get_object_or_404(
                my_submissions(request).select_for_update(of=("self",)), pk=pk
            )
            if application.stage in (Stage.ONBOARDED, Stage.REJECTED):
                raise NotesRefused(NOTES_LOCKED)
            job = application.job
            if job.status != JobStatus.ACTIVE or job.deleted_at is not None:
                raise NotesRefused(NOTES_JOB_CLOSED)
            form = SubmissionNotesSerializer(data=request.data, partial=True)
            form.is_valid(raise_exception=True)
            if form.validated_data:
                for field, value in form.validated_data.items():
                    setattr(application, field, value)
                application.save(update_fields=list(form.validated_data))
        return Response(self.get_serializer(self.get_queryset().get(pk=pk)).data)


@extend_schema_view(
    get=extend_schema(
        tags=["submissions"],
        operation_id="recruiters_submissions_cv_retrieve",
        responses={(200, "application/octet-stream"): OpenApiTypes.BINARY},
    )
)
class RecruiterSubmissionCvView(APIView):
    """The CV file exactly as it was sent with this submission."""

    permission_classes = (IsApprovedRecruiter,)

    def get(self, request: Request, pk: Any) -> FileResponse:
        return cv_response(get_object_or_404(my_submissions(request), pk=pk))


def job_or_404(request: Request, job_id: Any) -> Job:
    """Return 404 so callers cannot probe jobs outside their permission scope."""
    job = get_object_or_404(Job, pk=job_id)
    if not can_view_job(cast(User, request.user), job):
        raise Http404
    return job


@extend_schema_view(
    get=extend_schema(
        tags=["applications"],
        operation_id="jobs_applications_list",
        parameters=[
            OpenApiParameter("stage", OpenApiTypes.STR, enum=[value for value, _ in Stage.choices]),
            OpenApiParameter(
                "search", OpenApiTypes.STR, description="Candidate name or current title."
            ),
        ],
    )
)
class JobApplicationListView(ListAPIView[Application]):
    serializer_class = ApplicationListSerializer

    def get_serializer_context(self) -> dict[str, Any]:
        context: dict[str, Any] = dict(super().get_serializer_context())
        user = cast(User, self.request.user)
        context["visible_job_ids"] = set(jobs_visible_to(user).values_list("pk", flat=True))
        return context

    def get_queryset(self) -> QuerySet[Application]:
        job = job_or_404(self.request, self.kwargs["job_id"])
        queryset = Application.objects.filter(job=job).select_related(
            "candidate", "recruiter", "duplicate_of__job", "duplicate_of__recruiter"
        )

        stage = self.request.query_params.get("stage")
        if stage:
            if stage not in Stage.values:
                raise ValidationError(
                    {"stage": [f"Unknown stage '{stage}'."]}, code="invalid_request"
                )
            queryset = queryset.filter(stage=stage)

        search = (self.request.query_params.get("search") or "").strip()
        if search:
            queryset = queryset.filter(
                Q(candidate__full_name__icontains=search)
                | Q(candidate__current_title__icontains=search)
            )

        return queryset.order_by("-submitted_at")


@extend_schema_view(
    get=extend_schema(
        tags=["applications"],
        operation_id="applications_cv_retrieve",
        responses={(200, "application/octet-stream"): OpenApiTypes.BINARY},
    )
)
class ApplicationCvView(APIView):
    """Stream a single CV through the configured Django storage backend."""

    def get(self, request: Request, pk: Any) -> FileResponse:
        application = get_object_or_404(
            Application.objects.select_related("job", "candidate"), pk=pk
        )
        if not can_view_job(cast(User, request.user), application.job):
            raise Http404
        return cv_response(application)


def cv_response(application: Application) -> FileResponse:
    """Stream a submitted CV through the configured Django storage backend."""
    if not application.cv_file:
        raise Http404
    try:
        handle = application.cv_file.open("rb")
    except (FileNotFoundError, OSError) as exc:
        raise Http404 from exc

    filename = application.cv_filename or "cv.pdf"
    response = FileResponse(handle, content_type="application/octet-stream")
    response["Content-Disposition"] = content_disposition(filename)
    response["X-Content-Type-Options"] = "nosniff"
    return response


class CvParseCreateView(APIView):
    permission_classes = (IsApprovedRecruiter,)
    parser_classes = (MultiPartParser,)
    throttle_scope = "cv_parse"

    @extend_schema(
        tags=["candidates"],
        operation_id="cv_parses_create",
        request={"multipart/form-data": CvParseCreateSerializer},
        responses={202: CvParseSerializer},
    )
    def post(self, request: Request) -> Response:
        recruiter = approved_recruiter(cast(User, request.user))
        form = CvParseCreateSerializer(data=request.data, context={"recruiter": recruiter})
        form.is_valid(raise_exception=True)
        attempt = form.save()
        if attempt.status == CvParseStatus.QUEUED:
            transaction.on_commit(lambda: parse_cv.delay(str(attempt.pk)))
        return Response(CvParseSerializer(attempt).data, status=status.HTTP_202_ACCEPTED)


@extend_schema_view(
    get=extend_schema(
        tags=["candidates"], operation_id="cv_parses_retrieve", responses=CvParseSerializer
    )
)
class CvParseDetailView(RetrieveAPIView[CvParse]):
    permission_classes = (IsApprovedRecruiter,)
    serializer_class = CvParseSerializer
    queryset = CvParse.objects.none()

    def get_queryset(self) -> QuerySet[CvParse]:
        return CvParse.objects.filter(owner=approved_recruiter(cast(User, self.request.user)))


ORDERING_FIELDS = (
    "full_name",
    "created_at",
    "updated_at",
    "years_experience",
    "expected_salary",
)


class CandidateInUse(APIException):
    status_code = 409
    default_detail = coded(
        "This candidate has already been submitted to a job and cannot be deleted.",
        "candidate_in_use",
    )
    default_code = "candidate_in_use"


def pool_of(request: Request) -> QuerySet[Candidate]:
    recruiter = approved_recruiter(cast(User, request.user))
    return Candidate.objects.filter(owner=recruiter).annotate(submitted_count=Count("applications"))


@extend_schema_view(
    get=extend_schema(
        tags=["candidates"],
        operation_id="candidates_list",
        parameters=[
            OpenApiParameter("q", OpenApiTypes.STR),
            OpenApiParameter("is_expat", OpenApiTypes.BOOL),
            OpenApiParameter("skills", OpenApiTypes.STR),
            OpenApiParameter(
                "ordering",
                OpenApiTypes.STR,
                enum=sorted([*ORDERING_FIELDS, *(f"-{field}" for field in ORDERING_FIELDS)]),
            ),
        ],
    ),
    post=extend_schema(
        tags=["candidates"],
        operation_id="candidates_create",
        request=CandidateWriteSerializer,
        responses={201: CandidateSerializer},
    ),
)
class CandidateListCreateView(ListCreateAPIView[Candidate]):
    permission_classes = (IsApprovedRecruiter,)
    pagination_class = DefaultPagination
    queryset = Candidate.objects.none()

    def get_serializer_class(self) -> type[BaseSerializer[Candidate]]:
        return CandidateWriteSerializer if self.request.method == "POST" else CandidateSerializer

    def get_serializer_context(self) -> dict[str, Any]:
        return {
            **super().get_serializer_context(),
            "recruiter": approved_recruiter(cast(User, self.request.user)),
        }

    def get_queryset(self) -> QuerySet[Candidate]:
        queryset = pool_of(self.request)
        params = self.request.query_params
        try:
            search = parse_boolean(params.get("q") or "")
        except DjangoValidationError as error:
            raise ValidationError({"q": error.messages}) from error
        if search is not None:
            queryset = queryset.filter(search_vector=search)
        is_expat = params.get("is_expat")
        if is_expat is not None:
            queryset = queryset.filter(is_expat=is_expat.lower() in ("1", "true", "yes"))
        skills = [
            skill.strip() for skill in (params.get("skills") or "").split(",") if skill.strip()
        ]
        if skills:
            queryset = queryset.filter(skills__overlap=skills)
        ordering = params.get("ordering") or "full_name"
        if ordering.lstrip("-") not in ORDERING_FIELDS:
            raise ValidationError(
                {"ordering": [f"Cannot order by '{ordering}'."]}, code="invalid_request"
            )
        return queryset.order_by(ordering)

    def create(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        form = self.get_serializer(data=request.data)
        form.is_valid(raise_exception=True)
        candidate = form.save()
        return Response(
            CandidateSerializer(pool_of(request).get(pk=candidate.pk)).data,
            status=status.HTTP_201_CREATED,
        )


@extend_schema_view(
    get=extend_schema(
        tags=["candidates"], operation_id="candidates_retrieve", responses=CandidateSerializer
    ),
    patch=extend_schema(
        tags=["candidates"],
        operation_id="candidates_partial_update",
        request=CandidateWriteSerializer,
        responses={200: CandidateSerializer},
    ),
    delete=extend_schema(
        tags=["candidates"], operation_id="candidates_destroy", responses={204: None}
    ),
)
class CandidateDetailView(RetrieveUpdateDestroyAPIView[Candidate]):
    permission_classes = (IsApprovedRecruiter,)
    http_method_names = ("get", "patch", "delete", "head", "options")
    queryset = Candidate.objects.none()

    def get_queryset(self) -> QuerySet[Candidate]:
        return pool_of(self.request)

    def get_serializer_class(self) -> type[BaseSerializer[Candidate]]:
        return CandidateWriteSerializer if self.request.method == "PATCH" else CandidateSerializer

    def update(self, request: Request, *args: Any, **kwargs: Any) -> Response:
        candidate = self.get_object()
        form = CandidateWriteSerializer(candidate, data=request.data, partial=True)
        form.is_valid(raise_exception=True)
        form.save()
        return Response(CandidateSerializer(self.get_queryset().get(pk=candidate.pk)).data)

    def perform_destroy(self, instance: Candidate) -> None:
        with transaction.atomic():
            locked = Candidate.objects.select_for_update().filter(pk=instance.pk).first()
            if locked is None:
                return
            if locked.applications.exists():
                raise CandidateInUse
            locked.delete()


MAX_POOL_MATCHES = 5


class CandidateMatchView(APIView):
    """Profiles in your own pool that look like the same person, so a new CV doesn't copy them.

    POST rather than GET: the email and phone stay out of URLs and access logs.
    """

    permission_classes = (IsApprovedRecruiter,)

    @extend_schema(
        tags=["candidates"],
        operation_id="candidates_matches",
        request=CandidateMatchSerializer,
        responses={200: CandidateSerializer(many=True)},
    )
    def post(self, request: Request) -> Response:
        form = CandidateMatchSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        # Hash the same way Candidate.save does, so formatting differences still match.
        hashes = identity_hashes(Candidate(**form.validated_data))
        clauses = [Q(**{field: hashes[field]}) for field in HASH_FIELDS if hashes[field]]
        if not clauses:
            return Response([])
        matches = clauses[0]
        for clause in clauses[1:]:
            matches |= clause
        found = pool_of(request).filter(matches).order_by("-updated_at")[:MAX_POOL_MATCHES]
        return Response(CandidateSerializer(found, many=True).data)


class CandidateCvView(WriteScopedThrottleMixin, APIView):
    permission_classes = (IsApprovedRecruiter,)
    parser_classes = (MultiPartParser,)
    throttle_scope = "cv_submission"

    @extend_schema(
        tags=["candidates"],
        operation_id="candidates_cv_upload",
        request={"multipart/form-data": CandidateCvSerializer},
        responses={200: CandidateSerializer},
    )
    def put(self, request: Request, pk: Any) -> Response:
        candidate = get_object_or_404(pool_of(request), pk=pk)
        form = CandidateCvSerializer(data=request.data)
        form.is_valid(raise_exception=True)
        upload = form.validated_data["file"]
        previous_name = candidate.cv_file.name
        candidate.cv_file = upload
        candidate.cv_filename = upload.name or "cv.pdf"
        candidate.save(update_fields=("cv_file", "cv_filename", "updated_at"))
        if previous_name and previous_name != candidate.cv_file.name:
            storage = candidate.cv_file.storage
            transaction.on_commit(lambda: storage.delete(previous_name))
        return Response(CandidateSerializer(pool_of(request).get(pk=pk)).data)

    @extend_schema(
        tags=["candidates"],
        operation_id="candidates_cv_retrieve",
        responses={(200, "application/octet-stream"): OpenApiTypes.BINARY},
    )
    def get(self, request: Request, pk: Any) -> FileResponse:
        candidate = get_object_or_404(pool_of(request), pk=pk)
        if not candidate.cv_file:
            raise Http404
        try:
            handle = candidate.cv_file.open("rb")
        except (FileNotFoundError, OSError) as exc:
            raise Http404 from exc
        response = FileResponse(handle, content_type="application/octet-stream")
        response["Content-Disposition"] = content_disposition(candidate.cv_filename or "cv.pdf")
        response["X-Content-Type-Options"] = "nosniff"
        return response
