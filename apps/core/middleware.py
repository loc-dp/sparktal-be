from collections.abc import Callable

from django.http import HttpRequest, HttpResponse

NUL = "%00"


class WithoutNul:
    """Reads a query string as if its NUL characters had not been typed.

    Postgres stores none and refuses one in a query, so a search for it would be a 500. Taken out
    here it reaches no view, whatever the parameter and however the view reads it."""

    def __init__(self, get_response: Callable[[HttpRequest], HttpResponse]) -> None:
        self.get_response = get_response

    def __call__(self, request: HttpRequest) -> HttpResponse:
        query = request.META.get("QUERY_STRING", "")
        while NUL in query:  # `%%0000` holds another one once the first is out.
            query = query.replace(NUL, "")
            request.META["QUERY_STRING"] = query
        return self.get_response(request)
