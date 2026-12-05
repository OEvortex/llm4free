"""Offline tests for the NoteGPT provider (mocked session, no network)."""

from __future__ import annotations

import json
from contextlib import contextmanager
from typing import Any, Dict, Generator, List, cast

from llm4free.llm.notegpt import AVAILABLE_MODELS, NoteGPT


@contextmanager
def assert_raises(exc_type: type[Exception], match: str) -> Generator[None, None, None]:
    try:
        yield
    except exc_type as e:
        assert match in str(e), str(e)
        return
    raise AssertionError(f"expected {exc_type.__name__} containing {match!r}")


class FakeResponse:
    def __init__(
        self,
        status_code: int = 200,
        chunks: List[bytes] | None = None,
        payload: Any = None,
    ):
        self.status_code = status_code
        self.ok = status_code == 200
        self._chunks = chunks or []
        self._payload = payload
        self.text = json.dumps(payload) if payload is not None else ""

    def raise_for_status(self) -> None:
        if self.status_code != 200:
            raise IOError(f"HTTP {self.status_code}")

    def json(self) -> Any:
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_content(self, chunk_size: Any = None):  # noqa: ARG002
        return iter(self._chunks)


class FakeSession:
    def __init__(self, post_response: FakeResponse):
        self.post_response = post_response
        self.posts: List[Dict[str, Any]] = []
        self.headers: Dict[str, str] = {}
        self.proxies: Dict[str, str] = {}

    def get(self, url: str, **kwargs: Any) -> FakeResponse:
        return FakeResponse(
            payload={
                "code": 100000,
                "data": {
                    "t": 1,
                    "nonce": "n",
                    "sign": "s",
                    "secret_key": "k",
                    "app_id": "nc_ai_ng",
                    "uid": "u",
                },
            }
        )

    def post(self, url: str, **kwargs: Any) -> FakeResponse:
        self.posts.append({"url": url, **kwargs})
        return self.post_response


def make_client(post_response: FakeResponse) -> tuple[NoteGPT, FakeSession]:
    client = NoteGPT()
    session = FakeSession(post_response)
    cast(Any, client).session = session
    return client, session


def test_available_models_include_new_deepseek_ta_models() -> None:
    assert AVAILABLE_MODELS == [
        "gpt-4.1-mini",
        "gpt-4o-mini",
        "gemini-3.1-flash-lite",
        "deepseek-v4-flash",
        "TA/deepseek-ai/DeepSeek-V3",
        "TA/deepseek-ai/DeepSeek-R1",
    ]
    client = NoteGPT()
    assert client.models.list() == AVAILABLE_MODELS
    assert NoteGPT.required_auth is False


def test_error_payload_detection() -> None:
    from llm4free.llm.notegpt import Completions

    # Rejected model body from the live anonymous endpoint.
    with assert_raises(IOError, "164001"):
        Completions._raise_for_error_payload({"code": 164001, "message": "missing params"})
    # Success items (no code field, or code 100000) are not errors.
    Completions._raise_for_error_payload({"message": "Hi", "conversation_id": "x"})
    Completions._raise_for_error_payload({"code": 100000, "message": "success"})


def test_rejected_model_raises_instead_of_empty_completion() -> None:
    rejected = FakeResponse(chunks=[b'{"code": 164001, "message": "missing params", "data": null}'])
    client, _session = make_client(rejected)
    with assert_raises(IOError, "164001"):
        client.chat.completions.create(
            model="gpt-5-mini",
            messages=[{"role": "user", "content": "hi"}],
        )


def test_non_stream_success_and_model_passthrough() -> None:
    sse = (
        b'id: 1\nevent: message\ndata: {"message": "Hi", "conversation_id": "c"}\n\n'
        b"id: 2\nevent: message\ndata: [DONE]\n\n"
    )
    client, session = make_client(FakeResponse(chunks=[sse]))
    response = client.chat.completions.create(
        model="TA/deepseek-ai/DeepSeek-R1",
        messages=[{"role": "user", "content": "Say hi"}],
    )
    assert response.choices[0].message is not None
    assert response.choices[0].message.content == "Hi"
    assert response.model == "TA/deepseek-ai/DeepSeek-R1"
    payload = session.posts[0]["json"]
    assert payload["model"] == "TA/deepseek-ai/DeepSeek-R1"
    assert payload["end_flag"] is True
    assert payload["streaming"] is True
    assert "/api/v2/llm/completions?" in session.posts[0]["url"]
