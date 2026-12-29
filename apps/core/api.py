from django.utils.decorators import method_decorator
from django.views.decorators.csrf import ensure_csrf_cookie
from drf_spectacular.utils import extend_schema
from rest_framework import serializers, status
from rest_framework.permissions import AllowAny
from rest_framework.request import Request
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core import readiness


class HealthSerializer(serializers.Serializer[dict[str, str]]):
    status = serializers.CharField()


# Liveness: the process answers, whatever the database and Redis do. A comment, because a
# docstring would go into the API schema.
class HealthView(APIView):
    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = ()  # the default ones count in Redis

    @extend_schema(operation_id="health_retrieve", responses=HealthSerializer)
    def get(self, request: Request) -> Response:
        return Response({"status": "ok"})


class ReadyView(APIView):
    """Readiness: what a request needs answers. Public, so it names a failed part and no more."""

    authentication_classes = ()
    permission_classes = (AllowAny,)
    throttle_classes = ()  # the default ones count in Redis

    @extend_schema(exclude=True)
    def get(self, request: Request) -> Response:
        checks = readiness.run_checks()
        ready = all(checks.values())
        return Response(
            {
                "status": "ok" if ready else "unavailable",
                "checks": {name: "ok" if up else "failed" for name, up in checks.items()},
            },
            status=status.HTTP_200_OK if ready else status.HTTP_503_SERVICE_UNAVAILABLE,
            headers={"Cache-Control": "no-store"},
        )


class CsrfView(APIView):
    permission_classes = (AllowAny,)

    @extend_schema(operation_id="csrf_retrieve", request=None, responses={204: None})
    @method_decorator(ensure_csrf_cookie)
    def get(self, request: Request) -> Response:
        return Response(status=status.HTTP_204_NO_CONTENT)
