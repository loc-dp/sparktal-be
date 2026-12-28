from datetime import timedelta

from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound
from rest_framework.pagination import Cursor, CursorPagination
from rest_framework.request import Request


class ChannelCursorPagination(CursorPagination):
    """The chat list, newest activity first. The queryset must be annotated with `sort_at`."""

    page_size = 30
    page_size_query_param = "page_size"
    max_page_size = 100
    ordering = ("-sort_at", "-id")

    def decode_cursor(self, request: Request) -> Cursor | None:
        """DRF hands a cursor's position to the query unread, so a made-up one would be a 500,
        and takes a cursor it can read nothing from as the first page. Refuse both."""
        cursor = super().decode_cursor(request)
        if cursor is None or not request.query_params[self.cursor_query_param]:
            return cursor  # No cursor, or an empty one: the first page.
        if cursor == Cursor(offset=0, reverse=False, position=None):
            raise NotFound(self.invalid_cursor_message)
        if cursor.position is not None:
            try:
                moment = parse_datetime(str(cursor.position))
            except ValueError:  # Shaped like a time, but no such day or hour.
                moment = None
            # Our cursors are in UTC. Postgres refuses some offsets Python takes, such as +23:00.
            if moment is None or moment.utcoffset() != timedelta(0):
                raise NotFound(self.invalid_cursor_message)
        return cursor
