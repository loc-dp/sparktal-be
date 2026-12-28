"""`posting` is the one place that writes a chat message: what each kind of write sets off."""

from collections.abc import Callable, Iterator
from typing import Any
from unittest import mock

import pytest
from django.core.files.uploadedfile import SimpleUploadedFile

from apps.accounts.models import User
from apps.candidates.models import Application
from apps.candidates.tests.factories import ApplicationFactory
from apps.chat import posting
from apps.chat.models import Channel, Message, MessageKind

pytestmark = pytest.mark.django_db

OnCommit = Callable[..., Any]


@pytest.fixture
def queue_broadcast() -> Iterator[mock.Mock]:
    with mock.patch("apps.chat.posting.queue_broadcast") as patched:
        yield patched


@pytest.fixture
def announce() -> Iterator[mock.Mock]:
    with mock.patch("apps.chat.posting.announce") as patched:
        yield patched


def test_post_message_with_attachment_broadcasts_once(
    company_ta: User,
    thread: Channel,
    queue_broadcast: mock.Mock,
    settings: Any,
    tmp_path: Any,
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    settings.MEDIA_ROOT = str(tmp_path)
    content = b"%PDF-1.4 brief"
    with django_capture_on_commit_callbacks(execute=True):
        message = posting.post_message(
            thread,
            author=company_ta,
            attachment=SimpleUploadedFile("brief.pdf", content),
            client_id="c-1",
        )
        queue_broadcast.assert_not_called()  # only once the row is committed

    queue_broadcast.assert_called_once_with(message)
    assert queue_broadcast.call_args.args[0]._client_id == "c-1"
    stored = Message.objects.get(pk=message.pk)
    assert (stored.attachment_name, stored.attachment_size) == ("brief.pdf", len(content))
    assert stored.attachment.read() == content
    assert (stored.kind, stored.application) == (MessageKind.USER, thread.application)


def test_submission_system_line_is_silent(
    queue_broadcast: mock.Mock,
    announce: mock.Mock,
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    with django_capture_on_commit_callbacks(execute=True):
        application = ApplicationFactory()

    queue_broadcast.assert_not_called()
    announce.assert_not_called()
    line = Message.objects.get()
    assert (line.kind, line.author, line.application) == (MessageKind.SYSTEM, None, application)


def test_only_a_users_message_notifies(
    company_ta: User,
    thread: Channel,
    queue_broadcast: mock.Mock,
    announce: mock.Mock,
    django_capture_on_commit_callbacks: OnCommit,
) -> None:
    application = thread.application
    assert application is not None
    with django_capture_on_commit_callbacks(execute=True):
        line = posting.post_system_message(application, "Interview booked")
    queue_broadcast.assert_called_once_with(line)  # a system line is pushed, but notifies nobody
    announce.assert_not_called()

    message = posting.post_message(thread, author=company_ta, body="Hi")
    announce.assert_called_once_with(message, thread)


def test_a_system_line_does_not_read_its_application_again(
    thread: Channel, django_assert_num_queries: Any
) -> None:
    rows = Application.objects.select_related("job", "recruiter")
    application = rows.get(pk=thread.application_id)
    # The thread, a savepoint and its release, the message, the thread's last activity.
    with django_assert_num_queries(5):
        posting.post_system_message(application, "Interview booked")
