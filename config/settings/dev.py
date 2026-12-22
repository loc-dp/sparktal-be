from .base import *  # noqa: F403
from .base import ACCOUNT_RATE_LIMITS, MIDDLEWARE, REST_FRAMEWORK, env

DEBUG = env.bool("DJANGO_DEBUG", default=True)
API_DOCS_ENABLED = env.bool("API_DOCS_ENABLED", default=DEBUG)

ACCOUNT_RATE_LIMITS = {**ACCOUNT_RATE_LIMITS, "login": None}
REST_FRAMEWORK = {
    **REST_FRAMEWORK,
    "DEFAULT_THROTTLE_CLASSES": ["rest_framework.throttling.ScopedRateThrottle"],
}

MIDDLEWARE = [m for m in MIDDLEWARE if m != "whitenoise.middleware.WhiteNoiseMiddleware"]
