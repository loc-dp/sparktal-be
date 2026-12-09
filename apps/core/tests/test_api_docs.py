"""The interactive API docs and the raw schema are served only when API_DOCS_ENABLED is on."""

import importlib
from collections.abc import Callable, Iterator

import pytest
from django.conf import settings
from django.test import Client, override_settings
from django.urls import clear_url_caches

import config.urls

DOC_PATHS = ["/api/docs/", "/api/schema/"]


def _reload_urls() -> None:
    clear_url_caches()
    importlib.reload(config.urls)


@pytest.fixture
def docs_setting() -> Iterator[Callable[[bool], None]]:
    """Apply API_DOCS_ENABLED, rebuild the URLconf, and restore both afterwards."""
    contexts: list[override_settings] = []

    def apply(enabled: bool) -> None:
        ctx = override_settings(API_DOCS_ENABLED=enabled)
        ctx.enable()
        contexts.append(ctx)
        _reload_urls()

    yield apply
    for ctx in reversed(contexts):
        ctx.disable()
    _reload_urls()


@pytest.mark.parametrize("path", DOC_PATHS)
def test_docs_and_schema_are_404_when_disabled(
    client: Client, docs_setting: Callable[[bool], None], path: str
) -> None:
    docs_setting(False)
    assert client.get(path).status_code == 404


@pytest.mark.parametrize("path", DOC_PATHS)
def test_docs_and_schema_are_served_when_enabled(
    client: Client, docs_setting: Callable[[bool], None], path: str
) -> None:
    docs_setting(True)
    assert client.get(path).status_code == 200


def test_docs_are_off_under_test_settings(client: Client) -> None:
    assert settings.API_DOCS_ENABLED is False
    assert client.get("/api/docs/").status_code == 404
