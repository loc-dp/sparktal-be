"""Settings modules, imported the way a new process would import them.

Settings are read once, at import, so every case imports the module in a subprocess that sees
only the variables the test names: not this process's environment, not the developer's `.env`.
"""

import json
import os
import subprocess
import sys
from typing import Any

import pytest
from django.conf import settings

# Prints one JSON line about the module named on the command line. `sentry` holds the arguments
# of every `sentry_sdk.init` call, which is recorded instead of run.
SCRIPT = """
import importlib
import json
import sys

import environ
import sentry_sdk

calls = []
environ.Env.read_env = classmethod(lambda cls, *a, **k: None)
sentry_sdk.init = lambda **kw: calls.append(kw)
module = importlib.import_module(sys.argv[1])
report = {
    "conn_max_age": module.DATABASES["default"]["CONN_MAX_AGE"],
    "db_options": module.DATABASES["default"].get("OPTIONS"),
    "ops_email": module.SPARKTAL_OPS_EMAIL,
    "sentry": calls,
    "s3_backend": module.STORAGES["default"]["BACKEND"],
    "s3_options": module.STORAGES["default"].get("OPTIONS", {}),
    "s3_max_memory": module.AWS_S3_MAX_MEMORY_SIZE,
    "spend_alert": repr(module.LLM_DAILY_SPEND_ALERT_USD),
}
print(json.dumps(report, default=str))
"""

# The least production settings need to import. Throwaway values: nothing is contacted.
PROD_ENV = {
    "EMAIL_HOST": "localhost",
    "USE_S3": "True",
    "AWS_STORAGE_BUCKET_NAME": "b",
    "AWS_ACCESS_KEY_ID": "k",
    "AWS_SECRET_ACCESS_KEY": "s",
    "SPARKTAL_OPS_EMAIL": "ops@example.com",
    "SENTRY_DSN": "https://k@example.ingest.sentry.io/1",
}


def load_settings(module: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    """Import the settings `module` in a new interpreter whose environment is `env`."""
    return subprocess.run(
        [sys.executable, "-c", SCRIPT, module],
        cwd=settings.BASE_DIR,
        env={"PATH": os.environ["PATH"], "DJANGO_SECRET_KEY": "s" * 50, **env},
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
    )


def sentry_options(env: dict[str, str]) -> dict[str, Any]:
    """The arguments production settings give `sentry_sdk.init` under `env`."""
    result = load_settings("config.settings.prod", env)
    assert result.returncode == 0, result.stderr
    calls: list[dict[str, Any]] = json.loads(result.stdout)["sentry"]
    [options] = calls
    return options


def test_db_connections_are_not_persistent_by_default() -> None:
    result = load_settings("config.settings.base", {})

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["conn_max_age"] == 0


def test_db_conn_max_age_comes_from_the_environment() -> None:
    result = load_settings("config.settings.base", {"DB_CONN_MAX_AGE": "60"})

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["conn_max_age"] == 60


def test_db_connect_timeout_joins_the_options_of_the_database_url() -> None:
    env = {
        "DATABASE_URL": "postgres://u:p@localhost:5432/x?sslmode=require",
        "DB_CONNECT_TIMEOUT": "9",
    }

    result = load_settings("config.settings.base", env)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["db_options"] == {"sslmode": "require", "connect_timeout": 9}


def test_sentry_never_gets_locals_or_bodies() -> None:
    options = sentry_options(PROD_ENV)

    assert options["include_local_variables"] is False
    assert options["max_request_body_size"] == "never"
    assert options["send_default_pii"] is False


@pytest.mark.parametrize(
    ("env", "release"),
    [
        ({"SENTRY_RELEASE": "abc123"}, "abc123"),
        ({}, None),
        # An image built without the GIT_SHA build argument.
        ({"SENTRY_RELEASE": ""}, None),
    ],
)
def test_sentry_release_comes_from_the_image(env: dict[str, str], release: str | None) -> None:
    assert sentry_options(PROD_ENV | env)["release"] == release


def test_s3_files_spill_to_disk_and_links_use_signature_v4() -> None:
    result = load_settings("config.settings.base", PROD_ENV)

    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # django-storages' own default, 0, keeps a whole file in memory however large it is.
    assert report["s3_max_memory"] == 5 * 1024 * 1024
    assert report["s3_options"]["signature_version"] == "s3v4"


def test_s3_uploads_get_random_names() -> None:
    result = load_settings("config.settings.prod", PROD_ENV)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["s3_backend"] == "apps.core.storage.RandomNameS3Storage"


def test_ops_email_has_no_default() -> None:
    result = load_settings("config.settings.base", {})

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["ops_email"] == ""


@pytest.mark.parametrize("env", [{}, {"SPARKTAL_OPS_EMAIL": ""}], ids=["unset", "blank"])
def test_production_refuses_to_start_without_ops_email(env: dict[str, str]) -> None:
    without = {name: value for name, value in PROD_ENV.items() if name != "SPARKTAL_OPS_EMAIL"}

    result = load_settings("config.settings.prod", without | env)

    assert result.returncode != 0
    assert "SPARKTAL_OPS_EMAIL" in result.stderr


@pytest.mark.parametrize(
    ("env", "limit"),
    [
        ({}, "2"),
        ({"LLM_DAILY_SPEND_ALERT_USD": " "}, "2"),
        ({"LLM_DAILY_SPEND_ALERT_USD": "0"}, "0"),
        ({"LLM_DAILY_SPEND_ALERT_USD": "7.5"}, "7.5"),
    ],
    ids=["unset", "blank", "off", "set"],
)
def test_the_spend_alert_limit_is_a_decimal(env: dict[str, str], limit: str) -> None:
    result = load_settings("config.settings.base", env)

    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["spend_alert"] == f"Decimal('{limit}')"


@pytest.mark.parametrize("value", ["two", "2,5", "NaN", "Infinity"])
def test_a_spend_alert_limit_that_is_no_number_stops_the_start(value: str) -> None:
    result = load_settings("config.settings.base", {"LLM_DAILY_SPEND_ALERT_USD": value})

    assert result.returncode != 0
    assert "ImproperlyConfigured: LLM_DAILY_SPEND_ALERT_USD must be a number" in result.stderr


def test_an_unknown_log_format_is_refused() -> None:
    result = load_settings("config.settings.base", {"LOG_FORMAT": "xml"})

    assert result.returncode != 0
    assert "LOG_FORMAT must be text or json" in result.stderr
