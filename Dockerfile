# One Dockerfile for every environment. Pick the stage with `target`:
#   dev   the locked dependencies including the dev group; the source is bind-mounted
#         (compose.yaml).
#   prod  the default and last stage: runtime dependencies only, the source baked in, the
#         static files collected, no root. One image runs the API and the two Celery workers, one
#         of which runs beat too (compose.prod.yaml picks the command).

FROM python:3.13-slim-trixie@sha256:168d3a5d10f2152f8e8d77b6843ac82c22a846cfefeef7afdf9aa630404e82a7 AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    # The venv lives outside /app so a bind mount never shadows it and the macOS host venv
    # (different platform) is never reused inside the container.
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH="/opt/venv/bin:$PATH"

RUN apt-get update \
    && apt-get install -y --no-install-recommends libpq5 \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app


# The tool stage: uv is needed to install dependencies, not to run the app.
FROM base AS tools

COPY --from=ghcr.io/astral-sh/uv:0.12.17@sha256:10787c682e4184e4f290de1171fd4703dc63de99221f10fe1c99002ce7fa9acc /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./


FROM tools AS dev

RUN apt-get update \
    && apt-get install -y --no-install-recommends curl \
    && rm -rf /var/lib/apt/lists/*
RUN uv sync --frozen --no-install-project

EXPOSE 8000
CMD ["python", "manage.py", "runserver", "0.0.0.0:8000"]


FROM tools AS prod-deps

# The dev group (pytest, ruff, daphne, …) stays out of the image.
RUN uv sync --frozen --no-dev --no-install-project


FROM base AS prod

ENV DJANGO_SETTINGS_MODULE=config.settings.prod

RUN useradd --system --uid 10001 --home-dir /app --shell /usr/sbin/nologin app

COPY --from=prod-deps /opt/venv /opt/venv
# The code belongs to root and is read-only for `app`: a bug or an injected request cannot rewrite
# the source. The app writes only to /tmp (gunicorn, the beat schedule of worker-io, the export
# zips); media goes to S3 and the static files are collected below, at build time.
COPY --chown=root:root --chmod=u=rwX,go=rX . .

# collectstatic only reads the settings, so throwaway values stand in for the real ones,
# which exist only at run time.
RUN DJANGO_SECRET_KEY=build-only EMAIL_HOST=build-only USE_S3=True \
    AWS_STORAGE_BUCKET_NAME=build-only AWS_ACCESS_KEY_ID=build-only \
    AWS_SECRET_ACCESS_KEY=build-only SPARKTAL_OPS_EMAIL=build-only \
    python manage.py collectstatic --noinput

# The deploy scripts pass the commit being built; Sentry reports it as the release.
ARG GIT_SHA=""
ENV SENTRY_RELEASE=${GIT_SHA}

USER app

EXPOSE 8000

# UvicornWorker keeps the chat WebSockets working under gunicorn. WEB_CONCURRENCY sets the
# number of workers, and FORWARDED_ALLOW_IPS lets the reverse proxy name the client's address.
# Each worker is replaced after 5000 to 6000 requests, so slow memory growth cannot build up; a
# recycled worker closes its WebSockets and the app reconnects.
# No control socket (what `gunicornc` talks to; nothing here uses it): gunicorn would put it under
# the home directory, /app, which is read-only, and log a permission error at each start.
CMD ["gunicorn", "config.asgi:application", \
     "--worker-class", "uvicorn_worker.UvicornWorker", \
     "--bind", "0.0.0.0:8000", \
     "--timeout", "120", \
     "--access-logfile", "-", \
     "--max-requests", "5000", "--max-requests-jitter", "1000", \
     "--no-control-socket"]
