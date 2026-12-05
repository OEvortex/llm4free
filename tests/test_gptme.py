"""Offline tests for the GPT.me provider (mocked session, no network)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, cast

from llm4free.llm.gptme import GPTMe, _model_key


@contextmanager
def assert_raises(exc_type: type[Exception], match: str) -> Generator[None, None, None]:
    try:
        yield
    except exc_type as e:
        assert match in str(e), str(e)
        return
    raise AssertionError(f"expected {exc_type.__name__} containing {match!r}")


SSE_LINES = [
    'data: {"credits": 4, "bonus": "locked"}',
    "",
    'data: {"id": "gen-1", "object": "chat.completion.chunk", "created": 1, '
    '"model": "openai/gpt-6-luna", "choices": [{"index": 0, '
    '"delta": {"content": "Hello", "role": "assistant"}, "finish_reason": null}]}',
    'data: {"id": "gen-1", "object": "chat.completion.chunk", "created": 1, '
    '"model": "openai/gpt-6-luna", "choices": [{"index": 0, '
    '"delta": {"content": " there!", "role": "assistant"}, "finish_reason": null}]}',
    'data: {"id": "gen-1", "object": "chat.completion.chunk", "created": 1, '
    '"model": "openai/gpt-6-luna", "choices": [{"index": 0, '
    '"delta": {"content": "", "role": "assistant"}, "finish_reason": "stop"}], '
    '"usage": {"prompt_tokens": 11, "completion_tokens": 2, "total_tokens": 13}}',
    ": maxai-charged-cents 0.01",
    "data: [DONE]",
]


class FakeResponse:
    def __init__(self, status_code: int = 200, lines: List[str] | None = None, payload: Any = None):
        self.status_code = status_code
        self._lines = lines or []
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def iter_lines(self, decode_unicode: bool = False):  # noqa: ARG002
        return iter(self._lines)

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload


class FakeSession:
    def __init__(self, response: FakeResponse | None = None):
        self.response = response or FakeResponse(lines=SSE_LINES)
        self.posts: List[Dict[str, Any]] = []
        self.gets: List[Dict[str, Any]] = []

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.posts.append({"url": url, **kwargs})
        return self.response

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        self.gets.append({"url": url, **kwargs})
        return FakeResponse(payload={"credits": 4, "bonus": "locked"})


def make_client(response: FakeResponse | None = None) -> tuple[GPTMe, FakeSession]:
    client = GPTMe()
    session = FakeSession(response)
    cast(Any, client).session = session
    return client, session


def test_model_key_aliases() -> None:
    assert _model_key("gpt-6-luna") == "gpt-6-luna"
    assert _model_key("luna") == "gpt-6-luna"
    assert _model_key("GPT-6.1 Terra") == "gpt-6-1-terra"
    assert _model_key("openai/gpt-6-luna") == "gpt-6-luna"
    assert _model_key("terra") == "gpt-6-1-terra"
    assert _model_key("gpt-6-sol") == "gpt-6-sol"
    assert _model_key("gpt-99") is None


def test_non_stream_payload_and_response() -> None:
    client, session = make_client()
    response = client.chat.completions.create(
        model="gpt-6-luna",
        messages=[
            {"role": "system", "content": "Be terse."},
            {"role": "user", "content": "Say hello"},
        ],
        stream=False,
    )
    message = response.choices[0].message
    assert message is not None
    assert message.content == "Hello there!"
    assert response.choices[0].finish_reason == "stop"
    assert response.usage is not None
    assert response.usage.prompt_tokens == 11
    assert response.usage.completion_tokens == 2
    assert response.usage.total_tokens == 13

    assert len(session.posts) == 1
    post = session.posts[0]
    assert post["url"] == "https://gpt.me/api/chat"
    assert post["headers"]["Accept"] == "text/event-stream"
    # system prompt goes to `role`, not into messages
    assert post["json"] == {
        "model": "gpt-6-luna",
        "role": "Be terse.",
        "messages": [{"role": "user", "content": "Say hello"}],
    }
    # credits event was stored
    assert client.credits == 4
    assert client.bonus == "locked"


def test_stream_yields_deltas_and_final_usage() -> None:
    client, _session = make_client()
    chunks = list(
        client.chat.completions.create(
            model="terra",
            messages=[{"role": "user", "content": "hi"}],
            stream=True,
        )
    )
    pieces = [c.choices[0].delta.content for c in chunks if c.choices[0].delta.content]
    assert pieces == ["Hello", " there!"]
    assert chunks[-1].choices[0].finish_reason == "stop"
    assert chunks[-1].usage is not None
    assert chunks[-1].usage["prompt_tokens"] == 11
    assert all(c.model == "gpt-6-1-terra" for c in chunks)


def test_locked_and_unknown_models_make_no_request() -> None:
    client, session = make_client()
    with assert_raises(IOError, "model_locked"):
        client.chat.completions.create(
            model="gpt-6-sol",
            messages=[{"role": "user", "content": "hi"}],
        )
    with assert_raises(ValueError, "Unknown GPTMe model"):
        client.chat.completions.create(
            model="gpt-99",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert session.posts == []


def test_http_error_surfaces_upstream_code() -> None:
    error = FakeResponse(
        status_code=403,
        payload={"error": {"code": "model_locked", "message": "nope"}, "credits": 3},
    )
    client, _session = make_client(error)
    with assert_raises(IOError, "403 [model_locked] nope"):
        client.chat.completions.create(
            model="gpt-6-luna",
            messages=[{"role": "user", "content": "hi"}],
        )
    assert client.credits == 3


def test_context_window_and_role_truncation() -> None:
    client, session = make_client()
    long_system = "s" * 3000
    messages = [{"role": "system", "content": long_system}]
    messages.append({"role": "user", "content": "old " * 4000})  # 16000 chars
    messages.append({"role": "assistant", "content": "old reply"})
    messages.append({"role": "user", "content": "latest question"})
    client.chat.completions.create(model="gpt-6-luna", messages=messages)

    payload = session.posts[0]["json"]
    assert len(payload["role"]) == 2000
    # newest-first 10000-char budget: the 16000-char turn is dropped, and a
    # leading assistant turn is trimmed so context starts with the user
    assert payload["messages"] == [{"role": "user", "content": "latest question"}]


def test_get_credits() -> None:
    client, session = make_client()
    assert client.get_credits() == 4
    assert session.gets[0]["url"] == "https://gpt.me/api/chat?credits=1"
    assert client.bonus == "locked"


def test_models_listing() -> None:
    client = GPTMe()
    assert client.models.list() == ["gpt-6-luna", "gpt-6-1-terra"]
    assert GPTMe.get_models() == ["gpt-6-luna", "gpt-6-1-terra"]
    assert GPTMe.required_auth is False
