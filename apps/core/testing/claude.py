"""A stand-in for the Anthropic client, built from the SDK's own reply and error types."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import anthropic
import httpx2
from anthropic.types import Message, TextBlock, Usage

REQUEST = httpx2.Request("POST", "https://api.anthropic.com/v1/messages")


def reply(
    data: dict[str, Any] | None = None,
    *,
    text: str | None = None,
    stop_reason: str = "end_turn",
    model: str = "claude-haiku-5-5",
    input_tokens: int = 900,
    output_tokens: int = 120,
) -> Message:
    """A reply whose one text block is `text`, or else `data` as JSON."""
    block = TextBlock(type="text", text=json.dumps(data or {}) if text is None else text)
    # Built unchecked, as the SDK builds a reply: a stop reason it does not list still arrives.
    message = Message.model_construct(
        id="msg_test",
        type="message",
        role="assistant",
        model=model,
        content=[block],
        stop_reason=stop_reason,
        stop_sequence=None,
        usage=Usage(input_tokens=input_tokens, output_tokens=output_tokens),
    )
    message._request_id = "req_test"
    return message


def api_error(status: int | None, headers: dict[str, str] | None = None) -> anthropic.APIError:
    """What the SDK raises for an HTTP status; None means the API was never reached."""
    if status is None:
        return anthropic.APIConnectionError(request=REQUEST)
    error_class: type[anthropic.APIStatusError] = anthropic.APIStatusError
    if status == 429:
        error_class = anthropic.RateLimitError
    elif status == 529:
        error_class = anthropic.OverloadedError
    elif status >= 500:
        error_class = anthropic.InternalServerError
    response = httpx2.Response(status, request=REQUEST, headers=headers)
    return error_class(f"Error code: {status}", response=response, body=None)


def http_client(answer: httpx2.Response | Exception) -> anthropic.Anthropic:
    """The SDK's own client. Nothing leaves the process: every request gets `answer`."""

    def handler(_: httpx2.Request) -> httpx2.Response:
        if isinstance(answer, Exception):
            raise answer
        return answer

    return anthropic.Anthropic(
        api_key="test-key",
        max_retries=0,
        http_client=httpx2.Client(transport=httpx2.MockTransport(handler)),
    )


class FakeClaude:
    """Each `messages.create` takes the next step: a reply is returned, an exception raised.
    The last step repeats."""

    def __init__(self, *steps: Message | Exception) -> None:
        self.steps = steps
        self.calls: list[dict[str, Any]] = []
        self.messages = SimpleNamespace(create=self._create)

    def _create(self, **kwargs: Any) -> Message:
        self.calls.append(kwargs)
        step = self.steps[min(len(self.calls), len(self.steps)) - 1]
        if isinstance(step, Exception):
            raise step
        return step
