"""The submitted CV, for the company and for the recruiter who sent it."""

from typing import Any

from django.core.cache import cache
from django.http import Http404
from django.http.response import HttpResponseBase
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import extend_schema, extend_schema_view
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.documents import extract_text
from apps.core.http import file_response, open_or_404
from apps.hiring.access import shared_application_or_404
from apps.hiring.api import acting_user
from apps.hiring.cv import CvKind, cv_kind
from apps.hiring.serializers import CvTextSerializer


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"],
        operation_id="applications_cv_inline_retrieve",
        responses={(200, "application/pdf"): OpenApiTypes.BINARY},
    )
)
class CvInlineView(APIView):
    """The submitted PDF for the in-page viewer; other formats have no inline view."""

    def get(self, request: Request, pk: Any) -> HttpResponseBase:
        application = shared_application_or_404(acting_user(request), pk)
        if cv_kind(application.cv_filename) != CvKind.PDF:
            raise Http404
        response = file_response(
            request,
            open_or_404(application.cv_file),
            filename=application.cv_filename,
            content_type="application/pdf",
            inline=True,
        )
        # Opened straight in a tab, an uploaded PDF must not run with this origin's rights.
        response["Content-Security-Policy"] = "sandbox"
        return response


CV_TEXT_CACHE_TTL = 24 * 60 * 60


@extend_schema_view(
    get=extend_schema(
        tags=["hiring"], operation_id="applications_cv_text_retrieve", responses=CvTextSerializer
    )
)
class CvTextView(APIView):
    """The CV's text layer: how a DOCX is shown. Empty for DOC files and scans."""

    throttle_scope = "cv_text"

    def get(self, request: Request, pk: Any) -> Response:
        application = shared_application_or_404(acting_user(request), pk)
        if not application.cv_file:
            raise Http404
        cache_key = f"cv_text:{application.pk}:{application.cv_file.name}"
        cached = cache.get(cache_key)
        if cached is not None:
            return Response(CvTextSerializer({"text": cached}).data)
        try:
            with open_or_404(application.cv_file) as handle:
                extracted = extract_text(handle)
        except OSError as error:  # the read itself failed: on S3 the first seek downloads
            raise Http404 from error
        cache.set(cache_key, extracted, timeout=CV_TEXT_CACHE_TTL)
        return Response(CvTextSerializer({"text": extracted}).data)
