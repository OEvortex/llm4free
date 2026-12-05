"""Offline tests for the Toolbaz provider (mocked session, no network)."""

from __future__ import annotations

from contextlib import contextmanager
from typing import Any, Generator, cast

from llm4free.llm.toolbaz import Toolbaz


@contextmanager
def assert_raises(exc_type: type[Exception], match: str) -> Generator[None, None, None]:
    try:
        yield
    except exc_type as e:
        assert match in str(e), str(e)
        return
    raise AssertionError(f"expected {exc_type.__name__} containing {match!r}")


class FakeResponse:
    def __init__(self, status_code=200, text="", payload=None, chunks=None):
        self.status_code = status_code
        self.text = text
        self._payload = payload
        self._chunks = chunks or []

    def raise_for_status(self):
        if self.status_code >= 400:
            raise IOError(f"HTTP {self.status_code}")

    def json(self):
        if self._payload is None:
            raise ValueError("no json")
        return self._payload

    def iter_content(self, chunk_size=None):
        return iter(self._chunks)


class FakeSession:
    def __init__(self, writing_response):
        self.writing_response = writing_response
        self.headers = {}
        self.proxies = {}
        self.posts = []

    def post(self, url, data=None, **kwargs):
        self.posts.append({"url": url, "data": data, **kwargs})
        if url.endswith("token.php"):
            return FakeResponse(payload={"success": True, "token": "tok123"})
        return self.writing_response


def make_client(writing_response):
    client = Toolbaz()
    session = FakeSession(writing_response)
    cast(Any, client).session = session
    return client, session


def test_resolve_model_aliases_and_case_sensitive_slugs():
    client = Toolbaz()
    assert client.resolve_model(None) == Toolbaz.default_model
    assert client.resolve_model("auto") == Toolbaz.default_model
    assert client.resolve_model("GPT-4o (latest)") == "gpt-4o-latest"
    assert client.resolve_model("gpt-4o") == "gpt-4o-latest"
    assert client.resolve_model("toolbaz-v4.5-fast") == "toolbaz-v5"
    assert client.resolve_model("ToolBaz-v4") == "toolbaz_v4"
    assert client.resolve_model("toolbaz_v4") == "toolbaz_v4"
    # Upstream slugs are case-sensitive; lowercase input must map back.
    assert client.resolve_model("L3-Euryale-v2.1") == "L3-70B-Euryale-v2.1"
    assert client.resolve_model("l3-70b-euryale-v2.1") == "L3-70B-Euryale-v2.1"
    assert client.resolve_model("llama-4-maverick") == "Llama-4-Maverick"
    assert client.resolve_model("Gemini-2.5-Flash") == "gemini-2.5-flash"


def test_non_stream_strips_model_tag_and_passes_resolved_model():
    client, session = make_client(FakeResponse(text="Hello there.  [model: L3-70B-Euryale-v2.1] "))
    response = client.chat.completions.create(
        model="L3-Euryale-v2.1",
        messages=[{"role": "user", "content": "Say hi"}],
    )
    assert response.choices[0].message is not None
    assert response.choices[0].message.content.rstrip() == "Hello there."
    assert "[model:" not in response.choices[0].message.content
    assert response.model == "L3-70B-Euryale-v2.1"
    writing_posts = [p for p in session.posts if p["url"].endswith("writing.php")]
    assert writing_posts[0]["data"]["model"] == "L3-70B-Euryale-v2.1"
    assert writing_posts[0]["data"]["capcha"] == "tok123"


def test_stream_strips_model_tag():
    chunks = [b"Hello ", b"there  [model: gemini-2.5-flash] "]
    client, _session = make_client(FakeResponse(chunks=chunks))
    stream = client.chat.completions.create(
        model="gemini-2.5-flash",
        messages=[{"role": "user", "content": "Say hi"}],
        stream=True,
    )
    text = "".join(c.choices[0].delta.content or "" for c in stream if c.choices[0].delta.content)
    assert text.rstrip() == "Hello there"
    assert "[model:" not in text


def test_raise_on_error_includes_body():
    resp = FakeResponse(status_code=400, text="INVALID_MODEL")
    with assert_raises(ValueError, "HTTP 400: INVALID_MODEL"):
        Toolbaz.raise_on_error(resp)
    Toolbaz.raise_on_error(FakeResponse(status_code=200, text="ok"))


def test_token_prefix():
    client = Toolbaz()
    assert client.generate_token().startswith("d8TW0v")
