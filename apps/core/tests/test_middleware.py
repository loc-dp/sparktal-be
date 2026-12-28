"""`WithoutNul`: what the views see of a query string that holds NUL."""

import pytest
from django.http import HttpRequest, HttpResponse
from django.test import RequestFactory

from apps.core.middleware import WithoutNul


@pytest.mark.parametrize(
    ("query", "expected"),
    [
        ("q=a%00b&q=%00&%00job=1", {"q": ["ab", ""], "job": ["1"]}),
        # Typed as text: a percent sign and two zeros.
        ("q=100%2500", {"q": ["100%00"]}),
        # Taking one out must not make another.
        ("q=a%%0000", {"q": ["a"]}),
        ("q=%C4%90%E1%BA%B7ng", {"q": ["Đặng"]}),
        ("", {}),
    ],
)
def test_the_query_string_is_read_without_it(query: str, expected: dict[str, list[str]]) -> None:
    seen: dict[str, list[str]] = {}

    def view(request: HttpRequest) -> HttpResponse:
        seen.update(request.GET.lists())
        return HttpResponse()

    request = RequestFactory().get("/")
    request.META["QUERY_STRING"] = query
    WithoutNul(view)(request)

    assert seen == expected
