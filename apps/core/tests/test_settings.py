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
    "ops_email": module.SPARKTAL_OPS_EMAIL,
    "sentry": calls,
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
