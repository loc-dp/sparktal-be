from rest_framework.throttling import BaseThrottle, ScopedRateThrottle
from rest_framework.views import APIView

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


# Apply `throttle_scope` only to unsafe methods while keeping global read throttles.
# Kept as a comment (not a class docstring) so drf-spectacular does not copy it into OpenAPI.
class WriteScopedThrottleMixin(APIView):
    def get_throttles(self) -> list[BaseThrottle]:
        throttles = super().get_throttles()
        if self.request.method in SAFE_METHODS:
            return [t for t in throttles if not isinstance(t, ScopedRateThrottle)]
        return throttles
