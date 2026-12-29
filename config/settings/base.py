"""Settings shared by every environment. Values come from the environment / `.env`."""

from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any

import environ
from celery.schedules import crontab
from django.core.exceptions import ImproperlyConfigured
from kombu import Exchange, Queue

BASE_DIR = Path(__file__).resolve().parent.parent.parent

env = environ.Env()
environ.Env.read_env(BASE_DIR / ".env", overwrite=False)

INSECURE_DEV_SECRET_KEY = "django-insecure-dev-only-change-me"

SECRET_KEY = env.str("DJANGO_SECRET_KEY", default=INSECURE_DEV_SECRET_KEY)
DEBUG = env.bool("DJANGO_DEBUG", default=False)

if not DEBUG and SECRET_KEY == INSECURE_DEV_SECRET_KEY:
    raise ImproperlyConfigured(
        "DJANGO_SECRET_KEY must be set when DEBUG is off. The built-in fallback is "
        "for local development only."
    )
# Interactive API docs (/api/docs/) and the raw schema (/api/schema/). Dev and test settings
# re-derive the default from their own DEBUG; production forces it off unless set explicitly.
API_DOCS_ENABLED: bool = env.bool("API_DOCS_ENABLED", default=DEBUG)
ALLOWED_HOSTS: list[str] = env.list("DJANGO_ALLOWED_HOSTS", default=["localhost", "127.0.0.1"])

INSTALLED_APPS = [
    "daphne",
    "django.contrib.admin",
    "django.contrib.auth",
    "django.contrib.contenttypes",
    "django.contrib.sessions",
    "django.contrib.messages",
    "django.contrib.staticfiles",
    "django.contrib.postgres",
    "rest_framework",
    "drf_spectacular",
    "drf_spectacular_sidecar",
    "corsheaders",
    "django_filters",
    "guardian",
    "rules.apps.AutodiscoverRulesConfig",
    "simple_history",
    "phonenumber_field",
    "allauth",
    "allauth.account",
    "allauth.headless",
    "apps.core",
    "apps.accounts",
    "apps.companies",
    "apps.recruiters",
    "apps.jobs",
    "apps.candidates",
    "apps.exports",
    "apps.chat",
    "apps.hiring",
    "apps.notifications",
    "apps.ops",
]

MIDDLEWARE = [
    "django.middleware.security.SecurityMiddleware",
    "whitenoise.middleware.WhiteNoiseMiddleware",
    "corsheaders.middleware.CorsMiddleware",
    "django.contrib.sessions.middleware.SessionMiddleware",
    "apps.core.middleware.WithoutNul",
    "django.middleware.common.CommonMiddleware",
    "django.middleware.csrf.CsrfViewMiddleware",
    "django.contrib.auth.middleware.AuthenticationMiddleware",
    "apps.core.request_id.RequestContextMiddleware",
    "django.contrib.messages.middleware.MessageMiddleware",
    "django.middleware.clickjacking.XFrameOptionsMiddleware",
    "allauth.account.middleware.AccountMiddleware",
    "simple_history.middleware.HistoryRequestMiddleware",
]

ROOT_URLCONF = "config.urls"
WSGI_APPLICATION = "config.wsgi.application"
ASGI_APPLICATION = "config.asgi.application"

TEMPLATES = [
    {
        "BACKEND": "django.template.backends.django.DjangoTemplates",
        "DIRS": [],
        "APP_DIRS": True,
        "OPTIONS": {
            "context_processors": [
                "django.template.context_processors.request",
                "django.contrib.auth.context_processors.auth",
                "django.contrib.messages.context_processors.messages",
            ],
        },
    },
]

_database = env.db("DATABASE_URL", default="postgres://sparktal:sparktal@localhost:5432/sparktal")
DATABASES = {
    "default": {
        **_database,
        # Persistent connections must stay off under ASGI.
        "CONN_MAX_AGE": env.int("DB_CONN_MAX_AGE", default=0),
        "CONN_HEALTH_CHECKS": True,
        # Seconds to wait for Postgres to take a connection, so that one out of reach fails a
        # request, and the readiness probe, soon. Added to what the URL's query string set.
        "OPTIONS": {
            **_database.get("OPTIONS", {}),
            "connect_timeout": env.int("DB_CONNECT_TIMEOUT", default=5),
        },
    },
}
DEFAULT_AUTO_FIELD = "django.db.models.BigAutoField"

AUTH_USER_MODEL = "accounts.User"
AUTHENTICATION_BACKENDS = [
    "rules.permissions.ObjectPermissionBackend",
    "django.contrib.auth.backends.ModelBackend",
    "allauth.account.auth_backends.AuthenticationBackend",
]
PASSWORD_HASHERS = [
    "django.contrib.auth.hashers.Argon2PasswordHasher",
    "django.contrib.auth.hashers.PBKDF2PasswordHasher",
]
AUTH_PASSWORD_VALIDATORS = [
    {"NAME": "django.contrib.auth.password_validation.UserAttributeSimilarityValidator"},
    {"NAME": "django.contrib.auth.password_validation.MinimumLengthValidator"},
    {"NAME": "django.contrib.auth.password_validation.CommonPasswordValidator"},
    {"NAME": "django.contrib.auth.password_validation.NumericPasswordValidator"},
]

ANONYMOUS_USER_NAME = None
# `guardian` stays in INSTALLED_APPS for historical migration 0006_backfill_teams,
# but its DB-hitting auth backend is intentionally detached.
SILENCED_SYSTEM_CHECKS = ["guardian.W001"]

ACCOUNT_ADAPTER = "apps.accounts.adapter.AccountAdapter"
ACCOUNT_LOGIN_METHODS = {"email"}
ACCOUNT_SIGNUP_FIELDS = ["email*", "password1*"]
ACCOUNT_USER_MODEL_USERNAME_FIELD = None
ACCOUNT_EMAIL_VERIFICATION = "optional"
ACCOUNT_PREVENT_ENUMERATION = True
# Django's own setting, which allauth's reset-link token generator reads (it has no setting of
# its own in 65.x). The invite email is a reset link, so this is how long an invite stays valid.
PASSWORD_RESET_TIMEOUT = 3 * 24 * 60 * 60  # 3 days for the invite email
ACCOUNT_RATE_LIMITS: dict[str, str | None] = {
    "login": "120/m/ip",
    "login_failed": "30/5m/ip,5/5m/key",
    "reset_password": "3/10m/key",
    "reset_password_from_key": "10/10m/ip",
}

LANGUAGE_CODE = "en"
TIME_ZONE = "Asia/Ho_Chi_Minh"
USE_I18N = True
USE_TZ = True

STATIC_URL = "static/"
STATIC_ROOT = BASE_DIR / "staticfiles"
MEDIA_URL = "media/"
MEDIA_ROOT = BASE_DIR / "media"

USE_S3 = env.bool("USE_S3", default=False)
# Reading a file from S3 downloads all of it first. Above this size it goes to a temporary file;
# the library's default, 0, keeps any size in memory.
AWS_S3_MAX_MEMORY_SIZE = 5 * 1024 * 1024
STORAGES: dict[str, dict[str, Any]] = {
    "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
    "staticfiles": {"BACKEND": "django.contrib.staticfiles.storage.StaticFilesStorage"},
}
if USE_S3:
    STORAGES["default"] = {
        "BACKEND": "apps.core.storage.RandomNameS3Storage",
        "OPTIONS": {
            "bucket_name": env.str("AWS_STORAGE_BUCKET_NAME"),
            "access_key": env.str("AWS_ACCESS_KEY_ID"),
            "secret_key": env.str("AWS_SECRET_ACCESS_KEY"),
            "endpoint_url": env.str("AWS_S3_ENDPOINT_URL", default=None),
            "region_name": env.str("AWS_S3_REGION_NAME", default="auto"),
            "signature_version": "s3v4",  # R2 accepts no older signature on a presigned link
            "default_acl": None,
            "querystring_auth": True,
            "file_overwrite": False,
        },
    }

REDIS_URL = env.str("REDIS_URL", default="redis://localhost:6379/0")

# The socket timeouts end a call to a Redis that does not answer, which would otherwise block for
# ever: a send from worker-io (no task time limits) or from a request. socket_timeout must stay
# above the 5 s an idle websocket waits in BZPOPMIN.
CHANNEL_LAYERS: dict[str, dict[str, Any]] = {
    "default": {
        "BACKEND": "channels_redis.core.RedisChannelLayer",
        "CONFIG": {
            "hosts": [{"address": REDIS_URL, "socket_connect_timeout": 2, "socket_timeout": 10}]
        },
    },
}

CACHES = {
    "default": {
        "BACKEND": "django_redis.cache.RedisCache",
        "LOCATION": env.str("CACHE_URL", default=REDIS_URL.rsplit("/", 1)[0] + "/1"),
        # Finite, or a Redis that does not answer holds every throttled request for ever.
        "OPTIONS": {
            "CLIENT_CLASS": "django_redis.client.DefaultClient",
            "SOCKET_CONNECT_TIMEOUT": 2,
            "SOCKET_TIMEOUT": 5,
        },
        "KEY_PREFIX": "sparktal",
    }
}

CELERY_BROKER_URL = REDIS_URL
CELERY_RESULT_BACKEND = env.str("CELERY_RESULT_BACKEND", default=REDIS_URL)
CELERY_TASK_IGNORE_RESULT = True
CELERY_TASK_SOFT_TIME_LIMIT = env.int("CELERY_TASK_SOFT_TIME_LIMIT", default=120)
CELERY_TASK_TIME_LIMIT = env.int("CELERY_TASK_TIME_LIMIT", default=150)
CELERY_WORKER_MAX_TASKS_PER_CHILD = env.int("CELERY_WORKER_MAX_TASKS_PER_CHILD", default=200)
CELERY_TASK_ALWAYS_EAGER = False
CELERY_TASK_EAGER_PROPAGATES = True
CELERY_TIMEZONE = TIME_ZONE
CELERY_TASK_SERIALIZER = "json"
CELERY_ACCEPT_CONTENT = ["json"]
# Three queues, two workers (compose.prod.yaml): `worker` takes default and llm, `worker-io`
# takes io. worker-io runs a threads pool, which has no soft or hard time limits, so nothing
# routed to io may rely on the two above.
CELERY_TASK_DEFAULT_QUEUE = "default"
# A worker without -Q reads all of these instead of only the default one. `celery` is the queue of
# releases before the split. Each needs an exchange and key of its own: Celery gives a queue without
# them those of the default queue, and a message sent there would then land in all four.
CELERY_TASK_QUEUES = [
    Queue(name, Exchange(name), routing_key=name) for name in ("default", "llm", "io", "celery")
]
CELERY_TASK_ROUTES = {
    name: {"queue": queue}
    for name, queue in (
        ("candidates.parse_cv", "llm"),
        ("jobs.parse_jd", "llm"),
        ("core.send_email", "io"),
        ("notifications.push", "io"),
        ("chat.broadcast_message", "io"),
    )
}
# A worker keeps the handler of LOGGING below, so its lines carry the request id too.
CELERY_WORKER_HIJACK_ROOT_LOGGER = False
# A busy process reserves no second task that an idle one could run.
CELERY_WORKER_PREFETCH_MULTIPLIER = 1
# Requests publish tasks, so a broker that is gone or stalled must fail fast instead of holding
# them: without socket timeouts such a publish never returns. max_retries and interval_start cap
# the connection attempts of a publish with retry=False, which otherwise spends 6 s on a refused
# connection.
CELERY_BROKER_TRANSPORT_OPTIONS = {
    "socket_connect_timeout": 2,
    "socket_timeout": 5,
    "max_retries": 1,
    "interval_start": 0,
}
# Old rows the daily purge tasks delete for good. Application history is the product's stage
# timeline and is never purged.
NOTIFICATION_READ_RETENTION_DAYS = 180  # counted from when it was read
NOTIFICATION_RETENTION_DAYS = 365  # counted from when it was created, read or not
HISTORY_RETENTION_DAYS = 730  # job and company history

# Beat is a fork of worker-io: its schedule file needs protection from what it inherits.
CELERY_BEAT_SCHEDULER = "apps.core.beat.ForkSafeScheduler"
CELERY_BEAT_SCHEDULE = {
    "purge-expired-cv-exports": {
        "task": "exports.purge_expired_cv_exports",
        "schedule": crontab(minute=7),
    },
    "fail-stale-cv-exports": {
        "task": "exports.fail_stale_cv_exports",
        "schedule": crontab(minute="*/10"),
    },
    "purge-stale-cv-parses": {
        "task": "candidates.purge_stale_cv_parses",
        "schedule": crontab(minute=37),
    },
    "purge-stale-jd-parses": {
        "task": "jobs.purge_stale_jd_parses",
        "schedule": crontab(minute=47),
    },
    # Every 2 minutes: a parse whose worker died, or that no worker got, must not stay open.
    "reap-stuck-cv-parses": {
        "task": "candidates.reap_stuck_cv_parses",
        "schedule": crontab(minute="*/2"),
    },
    "reap-stuck-jd-parses": {
        "task": "jobs.reap_stuck_jd_parses",
        "schedule": crontab(minute="*/2"),
    },
    "alert-llm-spend": {
        "task": "core.alert_llm_spend",
        "schedule": crontab(minute="*/15"),
    },
    # Daily at 03:30: delete the LLM usage rows past their retention.
    "purge-llm-usage": {
        "task": "core.purge_llm_usage",
        "schedule": crontab(hour=3, minute=30),
    },
    # Daily at 03:15 Asia/Ho_Chi_Minh: prune expired Django sessions.
    "clear-expired-sessions": {
        "task": "core.clear_expired_sessions",
        "schedule": crontab(hour=3, minute=15),
    },
    # Daily at 03:40 and 03:50: delete the rows past their retention.
    "purge-old-notifications": {
        "task": "notifications.purge_old_notifications",
        "schedule": crontab(hour=3, minute=40),
    },
    "purge-old-history": {
        "task": "jobs.purge_old_history",
        "schedule": crontab(hour=3, minute=50),
    },
    # Daily at 07:00 Asia/Ho_Chi_Minh (CELERY_TIMEZONE).
    "scan-offer-expiring": {
        "task": "notifications.scan_offer_expiring",
        "schedule": crontab(hour=7, minute=0),
    },
    "scan-guarantee-ending": {
        "task": "notifications.scan_guarantee_ending",
        "schedule": crontab(hour=7, minute=0),
    },
}

EMAIL_BACKEND = "django.core.mail.backends.console.EmailBackend"
EMAIL_ALLOWED_RECIPIENTS: list[str] = []
# A stalled mail server must not hang its caller: an invite, sent inside the request, fails with
# a 502, and on worker-io, which has no task time limits, this is what ends the send.
EMAIL_TIMEOUT = env.int("EMAIL_TIMEOUT", default=10)
DEFAULT_FROM_EMAIL = env.str("DEFAULT_FROM_EMAIL", default="Sparktal <no-reply@sparktal.com>")
# Sparktal ops: told when a posted job waits for distribution and when a live job is edited.
SPARKTAL_OPS_EMAIL = env.str("SPARKTAL_OPS_EMAIL", default="")

# CV parsing with Claude. Both must be set; otherwise only the regex parser runs.
ANTHROPIC_API_KEY = env.str("ANTHROPIC_API_KEY", default="")
CV_PARSE_MODEL = env.str("CV_PARSE_MODEL", default="")
CV_PARSE_TIMEOUT_SECONDS = env.float("CV_PARSE_TIMEOUT_SECONDS", default=30.0)
# Parses a recruiter may start in any 24 hours; a re-upload of a file read before is free.
CV_PARSE_DAILY_LIMIT = env.int("CV_PARSE_DAILY_LIMIT", default=100)
# Job description autofill on Create new job, with the same key. Without a model it is off.
JD_PARSE_MODEL = env.str("JD_PARSE_MODEL", default="")
# Parses anyone at one company may start in any 24 hours.
JD_PARSE_DAILY_LIMIT = env.int("JD_PARSE_DAILY_LIMIT", default=50)
# A JD is copied out line by line, so the reply is several times longer than a CV's. Per attempt;
# the code caps it at 50 (CV: 30), and Celery retries.
JD_PARSE_TIMEOUT_SECONDS = env.float("JD_PARSE_TIMEOUT_SECONDS", default=50.0)
# USD per million tokens, for the cost estimate on each LlmUsage row. Checked 2026-12-29 against
# https://platform.claude.com/docs/en/about-claude/pricing. `long_prompt`, where a model has it,
# replaces the prices of a whole call whose prompt is longer than `over_tokens`.
LLM_PRICES_USD_PER_MTOK: dict[str, dict[str, Any]] = {
    "claude-haiku-5-5": {
        "input": "0.10",
        "output": "0.50",
        "cache_write": "0.125",
        "cache_read": "0.01",
        "long_prompt": {
            "over_tokens": 100_000,
            "input": "0.50",
            "output": "2.50",
            "cache_write": "0.625",
            "cache_read": "0.05",
        },
    },
    "claude-sonnet-5-5": {
        "input": "2.00",
        "output": "10.00",
        "cache_write": "2.50",
        "cache_read": "0.10",
    },
}


def _usd(name: str, default: str) -> Decimal:
    """The amount in the environment variable `name`; unset or blank means `default`."""
    value = env.str(name, default="").strip() or default
    try:
        amount = Decimal(value)
    except InvalidOperation:
        amount = Decimal("NaN")
    if not amount.is_finite():
        raise ImproperlyConfigured(f"{name} must be a number of US dollars, such as 2 or 7.5")
    return amount


# Ops are mailed once for a day (Asia/Ho_Chi_Minh) whose estimated cost reaches this; 0 turns the
# alert off.
LLM_DAILY_SPEND_ALERT_USD = _usd("LLM_DAILY_SPEND_ALERT_USD", default="2")
# LlmUsage rows older than this are deleted daily; 0 keeps them all.
LLM_USAGE_RETENTION_DAYS = env.int("LLM_USAGE_RETENTION_DAYS", default=400)

# Off: Sparktal assigns headhunters to jobs and the marketplace is closed (its URLs are 404).
MARKETPLACE_ENABLED = env.bool("MARKETPLACE_ENABLED", default=False)

FRONTEND_URL = env.str("FRONTEND_URL", default="http://localhost:3000")
# The API's own address, kept for links to the API host; ops emails now use FRONTEND_URL.
BACKEND_URL = env.str("BACKEND_URL", default="http://localhost:8001")

HEADLESS_ONLY = True
# Only the web app's browser client (session cookie + CSRF); the token-based app client is off.
HEADLESS_CLIENTS = ("browser",)
HEADLESS_FRONTEND_URLS = {
    "account_reset_password": f"{FRONTEND_URL}/forgot-password",
    "account_reset_password_from_key": f"{FRONTEND_URL}/reset-password?key={{key}}",
    "account_signup": f"{FRONTEND_URL}/sign-in",
}
HEADLESS_SERVE_SPECIFICATION = False
FRONTEND_ORIGINS: list[str] = env.list("FRONTEND_ORIGINS", default=["http://localhost:3000"])
CORS_ALLOWED_ORIGINS = FRONTEND_ORIGINS
CORS_ALLOW_CREDENTIALS = True
CSRF_TRUSTED_ORIGINS = FRONTEND_ORIGINS

REST_FRAMEWORK = {
    "DEFAULT_AUTHENTICATION_CLASSES": ["rest_framework.authentication.SessionAuthentication"],
    "DEFAULT_PERMISSION_CLASSES": ["rest_framework.permissions.IsAuthenticated"],
    "DEFAULT_PAGINATION_CLASS": "apps.core.pagination.DefaultPagination",
    "PAGE_SIZE": 25,
    "EXCEPTION_HANDLER": "apps.core.exceptions.api_exception_handler",
    # Times are a job's working hours (spec 2026-12-06 §3): "08:30" out, with or without
    # seconds in.
    "TIME_FORMAT": "%H:%M",
    "TIME_INPUT_FORMATS": ["%H:%M", "%H:%M:%S"],
    "DEFAULT_SCHEMA_CLASS": "drf_spectacular.openapi.AutoSchema",
    "DEFAULT_THROTTLE_CLASSES": [
        "rest_framework.throttling.ScopedRateThrottle",
        "rest_framework.throttling.UserRateThrottle",
        "rest_framework.throttling.AnonRateThrottle",
    ],
    "DEFAULT_THROTTLE_RATES": {
        "user": "300/min",
        "anon": "60/min",
        "cv_parse": "60/hour",
        "jd_parse": "60/hour",
        "job_comment": "30/min",
        "public_job": "60/min",
        "company_image": "15/min",
        "member_invite": "20/hour",
        "chat_message": "60/min",
        "cv_submission": "60/hour",
        "cv_text": "60/min",
    },
}

SPECTACULAR_SETTINGS = {
    "TITLE": "Sparktal API",
    "DESCRIPTION": "Sparktal Platform V.1 — Company portal API.",
    "VERSION": "1.0.0",
    "SERVE_INCLUDE_SCHEMA": False,
    "COMPONENT_SPLIT_REQUEST": True,
    "SCHEMA_PATH_PREFIX": r"/api/v1",
    # Setting the list replaces drf-spectacular's default, so its enum hook is named again.
    "POSTPROCESSING_HOOKS": [
        "drf_spectacular.hooks.postprocess_schema_enums",
        "apps.core.schema.add_error_responses",
    ],
    "ENUM_NAME_OVERRIDES": {
        "LocationEnum": "apps.companies.models.Location.choices",
        "CvExportStatusEnum": "apps.exports.models.CvExportStatus.choices",
        "CvParseReaderEnum": "apps.candidates.models.CvParseReader.choices",
        "JobStatusEnum": "apps.jobs.models.JobStatus.choices",
        "InterviewFormatEnum": "apps.hiring.models.InterviewFormat.choices",
        "VerdictEnum": "apps.hiring.models.Verdict.choices",
        "ApplicationActionEnum": "apps.hiring.workflow.Action.choices",
        "CvKindEnum": "apps.hiring.cv.CvKind.choices",
        "ChangeKindEnum": "apps.jobs.models.ChangeKind.choices",
        "ChangeStatusEnum": "apps.jobs.models.ChangeStatus.choices",
        "BountyTypeEnum": "apps.jobs.models.BountyType.choices",
        "RecruiterProfileStatusEnum": "apps.recruiters.models.RecruiterStatus.choices",
        "PlacementStatusEnum": "apps.hiring.placements.PlacementStatus.choices",
        "PayoutStatusEnum": "apps.hiring.placements.PayoutStatus.choices",
        "PlacementOutcomeEnum": "apps.hiring.models.PlacementOutcome.choices",
        "LeaveReasonEnum": "apps.hiring.models.LeaveReason.choices",
        "RejectReasonEnum": "apps.candidates.models.RejectReason.choices",
        "StageEntryKindEnum": "apps.hiring.history.StageEntryKind.choices",
        "QueueKindEnum": "apps.hiring.queues.QUEUE_KINDS",
        "QueueGroupEnum": "apps.hiring.queues.QUEUE_GROUPS",
        "NotificationKindEnum": "apps.notifications.kinds.NotificationKind.choices",
        "HomeActionKindEnum": "apps.companies.serializers.HOME_ACTION_KINDS",
        # These two sit on more than one component or property: unnamed here, the hook would
        # rename the enum the client already has.
        "MessageKindEnum": "apps.chat.models.MessageKind.choices",
        "StageEnum": "apps.candidates.models.Stage.choices",
    },
    "SWAGGER_UI_DIST": "SIDECAR",
    "SWAGGER_UI_FAVICON_HREF": "SIDECAR",
    "REDOC_DIST": "SIDECAR",
}

# "text", or "json" for one object a line.
LOG_FORMAT = env.str("LOG_FORMAT", default="").strip() or "text"
if LOG_FORMAT not in ("text", "json"):
    raise ImproperlyConfigured("LOG_FORMAT must be text or json")

LOGGING = {
    "version": 1,
    "disable_existing_loggers": False,
    "filters": {
        "context": {"()": "apps.core.logs.ContextFilter"},
    },
    "formatters": {
        "text": {
            "format": (
                "%(asctime)s %(levelname)s %(name)s [%(request_id)s %(user_id)s] %(message)s"
            ),
        },
        "json": {"()": "apps.core.logs.JsonFormatter"},
    },
    "handlers": {
        "console": {
            "class": "logging.StreamHandler",
            "filters": ["context"],
            "formatter": LOG_FORMAT,
        },
    },
    "root": {"handlers": ["console"], "level": "INFO"},
}

# Staging only (`manage.py scrub_staging`, scripts/staging-copy-prod-db.sh): the scrub refuses to
# run unless this is true, so a production env, which never sets it, cannot be scrubbed.
STAGING_SCRUB_ALLOWED: bool = env.bool("STAGING_SCRUB_ALLOWED", default=False)
# People who keep their real email on staging and sign in with STAGING_STAFF_PASSWORD.
STAGING_KEEP_EMAILS: list[str] = env.list("STAGING_KEEP_EMAILS", default=[])
STAGING_STAFF_PASSWORD: str = env.str("STAGING_STAFF_PASSWORD", default="")
