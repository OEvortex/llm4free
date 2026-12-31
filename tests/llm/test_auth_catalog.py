"""Tests for the catalog-driven API-key provider layer.

Covers the YAML catalog, model fetching/caching, provider hooks, and the
generated providers in ``llm4free.llm.Auth.unified``.
No network access is required: model fetches are monkeypatched and chat
completions run against a fake transport session.
"""

from __future__ import annotations

import json
import time
from typing import Any, Dict, List

import pytest

from llm4free.llm.Auth import catalog, hooks, model_fetcher, unified
from llm4free.llm.Auth.catalog import ModelParserConfig, _parse_entry


# --- catalog ---------------------------------------------------------------
def test_packaged_catalog_loads() -> None:
    providers = catalog.list_providers()
    assert len(providers) >= 13
    slugs = [p.slug for p in providers]
    assert len(slugs) == len(set(slugs))
    assert slugs[0] == "nvidia"
    assert {p.class_name for p in providers}.issuperset({"Nvidia", "OpenRouter", "Cerebras"})


def test_every_entry_has_endpoint_and_family() -> None:
    for info in catalog.list_providers():
        assert info.base_url.startswith("https://"), info.slug
        assert info.family in ("openai_compat", "anthropic"), info.slug


def test_transport_block_is_parsed() -> None:
    cerebras = catalog.get("cerebras")
    assert cerebras is not None
    transport = cerebras.transport
    assert transport.default_max_tokens == 40000
    assert transport.default_top_p == 0.8
    assert transport.proxies_on_session is True
    assert transport.count_delta_tokens is False
    assert transport.stream_error_suffix == "request"

    openrouter = catalog.get("openrouter")
    assert openrouter is not None
    assert openrouter.transport.stream_via_module is True
    assert openrouter.transport.delta_content_keys == ("content", "reasoning_content")
    assert openrouter.transport.non_stream_tool_calls is True


def test_describe_reports_configuration(catalog_entry: Dict[str, Any]) -> None:
    info = _parse_entry(catalog_entry)
    described = catalog.describe(info)
    assert described["slug"] == "unit-test-provider"
    assert described["configured"] is False
    assert described["generated"] is True
    assert described["supports"] == {"tools": True, "vision": True, "thinking": False}


def test_detect_provider_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for info in catalog.list_providers():
        if info.api_key_env:
            monkeypatch.delenv(info.api_key_env, raising=False)
    monkeypatch.delenv("LLM4FREE_PROVIDER", raising=False)

    monkeypatch.setenv("GROQ_API_KEY", "gsk-test")
    assert catalog.detect_provider_from_env().slug == "groq"

    monkeypatch.setenv("LLM4FREE_PROVIDER", "cerebras")
    assert catalog.detect_provider_from_env().slug == "cerebras"


def test_custom_provider_dir_is_loaded(
    tmp_path, monkeypatch: pytest.MonkeyPatch, catalog_entry
) -> None:
    entry_file = tmp_path / "custom.yaml"
    entry_file.write_text(json.dumps({"providers": [catalog_entry]}), encoding="utf-8")
    monkeypatch.setenv(catalog.PROVIDER_DIR_ENV, str(tmp_path))
    try:
        catalog.reload()
        info = catalog.get("unit-test-provider")
        assert info is not None
        assert info.display_name == "Unit Test"
        assert "unit-test-provider" in catalog.slugs()
    finally:
        monkeypatch.delenv(catalog.PROVIDER_DIR_ENV, raising=False)
        catalog.reload()
    assert catalog.get("unit-test-provider") is None


# --- model fetching --------------------------------------------------------
def test_parse_models_maps_declared_fields() -> None:
    payload = {
        "data": [
            {
                "id": "gpt-4o",
                "name": "GPT-4o",
                "context_length": 128000,
                "max_completion_tokens": 16384,
            },
            {"id": "vision-model", "architecture": {"input_modalities": ["text", "image"]}},
            {"name": "no id"},
        ]
    }
    models = model_fetcher.parse_models(payload, ModelParserConfig(), slug="test")
    assert [m.id for m in models] == ["gpt-4o", "vision-model"]
    assert models[0].context_length == 128000
    assert models[0].max_output_tokens == 16384
    assert models[1].supports_images is True


def test_parse_models_flatten_field() -> None:
    parser = ModelParserConfig(flatten_field="model")
    payload = {"data": [{"model": {"id": "inner-model", "context_length": 4096}}]}
    models = model_fetcher.parse_models(payload, parser, slug="test")
    assert [m.id for m in models] == ["inner-model"]
    assert models[0].context_length == 4096


def test_cache_roundtrip_and_cooldown(tmp_path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))
    models = [model_fetcher.FetchedModel(id="m1", name="Model 1", provider="demo")]
    model_fetcher._write_cache("demo", models, cooldown_minutes=60)

    fresh = model_fetcher._read_cache("demo", check_cooldown=True)
    assert fresh is not None and [m.id for m in fresh] == ["m1"]

    # Rewrite with an old timestamp and a zero cooldown: now considered stale.
    path = model_fetcher._cache_path("demo")
    data = json.loads(path.read_text())
    data["fetched_at"] = time.time() - 3600
    data["cooldown_minutes"] = 1
    path.write_text(json.dumps(data))

    assert model_fetcher._read_cache("demo", check_cooldown=True) is None
    stale = model_fetcher._read_cache("demo", check_cooldown=False)
    assert stale is not None and stale[0].id == "m1"


def test_get_fetched_models_falls_back_to_known_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path
) -> None:
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))
    info = catalog.get("nvidia")
    assert info is not None
    monkeypatch.setattr(model_fetcher, "fetch_models", lambda *a, **k: [])
    models = model_fetcher.get_fetched_models(info)
    assert [m.id for m in models] == list(info.known_models)


def test_fetch_models_uses_catalog_parser(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))
    info = catalog.get("nvidia")
    assert info is not None
    captured: Dict[str, Any] = {}

    class FakeResponse:
        status_code = 200

        def json(self) -> Dict[str, Any]:
            return {"data": [{"id": "meta/llama-3.3-70b-instruct", "context_length": 131072}]}

    class FakeSession:
        def get(self, url: str, **kwargs: Any) -> FakeResponse:
            captured["url"] = url
            captured["headers"] = kwargs.get("headers", {})
            captured["impersonate"] = kwargs.get("impersonate")
            return FakeResponse()

    monkeypatch.setattr(model_fetcher, "Session", FakeSession)
    models = model_fetcher.fetch_models(info, api_key="nvapi-test")

    assert captured["url"] == info.models_url
    assert captured["headers"]["Authorization"] == "Bearer nvapi-test"
    assert captured["impersonate"] == "chrome120"
    assert [m.id for m in models] == ["meta/llama-3.3-70b-instruct"]
    # Cached for the next call.
    assert [m.id for m in model_fetcher.get_fetched_models(info)] == ["meta/llama-3.3-70b-instruct"]


def test_fetch_models_swallows_errors(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))
    info = catalog.get("nvidia")
    assert info is not None

    class BoomSession:
        def get(self, *a: Any, **k: Any) -> Any:
            raise RuntimeError("offline")

    monkeypatch.setattr(model_fetcher, "Session", BoomSession)
    assert model_fetcher.fetch_models(info) == []


# --- hooks -----------------------------------------------------------------
def test_headers_and_payload_hooks() -> None:
    info = catalog.get("nvidia")
    assert info is not None
    hooks.reset_listeners()
    try:

        @hooks.register_headers_listener
        def add_trace(provider, headers):
            assert provider.slug == "nvidia"
            return {"X-Trace-Id": "abc123"}

        @hooks.register_request_listener
        def add_seed(provider, payload):
            return {**payload, "seed": 7}

        merged = hooks.apply_headers(info, {"Accept": "application/json"})
        assert merged["X-Trace-Id"] == "abc123"

        payload = hooks.apply_request_hooks(info, {"model": "m"})
        assert payload["seed"] == 7
        assert hooks.listener_count() == {"headers": 1, "request": 1, "error": 0}
    finally:
        hooks.reset_listeners()
    assert hooks.listener_count()["headers"] == 0


def test_error_listener_sees_failures() -> None:
    info = catalog.get("nvidia")
    assert info is not None
    seen: List[str] = []
    hooks.reset_listeners()
    try:

        @hooks.register_error_listener
        def record(provider, error):
            seen.append(f"{provider.slug}:{type(error).__name__}")
            return False

        assert hooks.notify_error(info, ValueError("nope")) is False
        assert seen == ["nvidia:ValueError"]
    finally:
        hooks.reset_listeners()


# --- generated providers ---------------------------------------------------
def test_generated_provider_requires_api_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    cls = unified.get_provider_class("nvidia")
    with pytest.raises(ValueError, match="API key is required"):
        cls()


def test_generated_provider_builds_client(monkeypatch: pytest.MonkeyPatch, tmp_path) -> None:
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))
    monkeypatch.setattr(model_fetcher, "fetch_models", lambda *a, **k: [])
    monkeypatch.setattr(
        unified.OpenAICompatibleProvider, "_start_background_model_fetch", lambda *a, **k: None
    )

    cls = unified.get_provider_class("nvidia")
    provider = cls(api_key="nvapi-test")

    assert provider.base_url == "https://integrate.api.nvidia.com/v1/chat/completions"
    assert provider.headers["Authorization"] == "Bearer nvapi-test"
    assert provider.headers["Content-Type"] == "application/json"
    assert provider.timeout == 30
    assert list(provider.models.list()) == list(cls.AVAILABLE_MODELS)
    assert provider.chat.completions.info.slug == "nvidia"


def test_package_exports_generated_classes() -> None:
    from llm4free.llm.Auth import Cerebras, Nvidia, OpenRouter

    assert Nvidia is unified.get_provider_class("nvidia")
    assert Cerebras is unified.get_provider_class("cerebras")
    assert OpenRouter is unified.get_provider_class("openrouter")


def test_only_deepai_stays_hand_written() -> None:
    """Every key-based provider is generated from the catalog except deep_ai."""
    hand_written = [info.slug for info in catalog.list_providers() if not info.is_generated]
    assert hand_written == ["deepai"]

    deepai = catalog.get("deepai")
    assert deepai is not None and deepai.implemented_by == "deep_ai"
    with pytest.raises(ValueError, match="implemented by"):
        unified.get_provider_class("deepai")

    from llm4free.llm.Auth.deep_ai import DeepAI  # historical import path still works

    assert DeepAI.__name__ == "DeepAI"


def test_unknown_slug_raises() -> None:
    with pytest.raises(KeyError):
        unified.get_provider_class("does-not-exist")


# --- completions through the fake transport --------------------------------
class _FakeResponse:
    status_code = 200

    def __init__(self, stream: bool) -> None:
        self._stream = stream
        self.text = json.dumps(_BODY)
        self.headers = {"content-type": "text/event-stream" if stream else "application/json"}

    def raise_for_status(self) -> None:
        return None

    def json(self) -> Dict[str, Any]:
        return dict(_BODY)

    def iter_lines(self, decode_unicode: bool = False):
        for line in _SSE:
            yield line if decode_unicode else line.encode()


_BODY: Dict[str, Any] = {
    "id": "chatcmpl-1",
    "created": 1_700_000_000,
    "model": "test-model",
    "choices": [
        {"index": 0, "message": {"role": "assistant", "content": "Hi"}, "finish_reason": "stop"}
    ],
    "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
}

_SSE = [
    'data: {"id":"c1","choices":[{"index":0,"delta":{"role":"assistant","content":"Hi"},"finish_reason":null}]}',
    'data: {"id":"c1","choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
    '"usage":{"prompt_tokens":3,"completion_tokens":1,"total_tokens":4}}',
    "data: [DONE]",
]


class _FakeSession:
    def __init__(self) -> None:
        self.headers: Dict[str, str] = {}
        self.proxies: Dict[str, str] = {}
        self.last_json: Dict[str, Any] = {}

    def post(self, url: str, **kwargs: Any) -> _FakeResponse:
        self.last_json = kwargs.get("json") or {}
        return _FakeResponse(stream=bool(kwargs.get("stream")))


class _FakeClient:
    def __init__(self, slug: str) -> None:
        info = catalog.get(slug)
        assert info is not None
        self.base_url = info.base_url
        self.headers = {"Authorization": "Bearer test"}
        self.timeout = 30
        self.session = _FakeSession()


def test_catalog_completions_stream_and_non_stream() -> None:
    completions = unified.completions_class_for("nvidia")(_FakeClient("nvidia"))

    chunks = list(
        completions.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=True)
    )
    # one content delta, the provider's finish_reason chunk, then the synthetic stop
    assert [c.choices[0].delta.content for c in chunks] == ["Hi", None, None]
    assert chunks[1].choices[0].finish_reason == "stop"
    assert chunks[-1].choices[0].finish_reason == "stop"

    response = completions.create(
        model="m", messages=[{"role": "user", "content": "hi"}], stream=False
    )
    assert response.choices[0].message.content == "Hi"
    assert response.usage is not None and response.usage.total_tokens == 4


def test_catalog_completions_apply_request_hooks() -> None:
    completions = unified.completions_class_for("nvidia")(_FakeClient("nvidia"))
    hooks.reset_listeners()
    try:
        hooks.register_request_listener(lambda info, payload: {**payload, "seed": 11})
        completions.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=False)
        assert completions._client.session.last_json["seed"] == 11
    finally:
        hooks.reset_listeners()


def test_legacy_transport_providers_keep_their_shape() -> None:
    groq = unified.completions_class_for("groq")(_FakeClient("groq"))
    assert groq.config.send_headers is False
    assert groq.config.stream_final_chunk is False
    assert groq.config.stream_chunk_usage is False
    assert groq.config.default_max_tokens == 2049
    assert groq.post_impersonate == "chrome110"
    # no synthetic stop chunk, no usage dict, role copied through
    chunks = list(groq.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=True))
    assert [c.choices[0].delta.content for c in chunks] == ["Hi", None]
    assert all(c.usage is None for c in chunks)

    zenmux = unified.completions_class_for("zenmux")(_FakeClient("zenmux"))
    assert zenmux.config.stream_extra == {"stream_options": {"include_usage": True}}
    zenmux_stream = list(
        zenmux.create(model="m", messages=[{"role": "user", "content": "hi"}], stream=True)
    )
    assert zenmux_stream[-1].choices[0].finish_reason == "stop"
    assert zenmux._client.session.last_json.get("stream_options") == {"include_usage": True}

    together = unified.completions_class_for("together")(_FakeClient("together"))
    assert together.config.usage_mode == "estimate"
    assert together.config.accepts_stop is True


def test_cerebras_generated_transport_keeps_its_quirks() -> None:
    completions = unified.completions_class_for("cerebras")(_FakeClient("cerebras"))
    assert completions.default_max_tokens == 40000
    assert completions.default_top_p == 0.8
    assert completions.count_delta_tokens is False
    assert completions.proxies_on_session is True
    assert completions.stream_error_suffix == "request"


# --- end to end against a local server -------------------------------------
class _LocalHandler:
    """Serves a tiny OpenAI-compatible surface on 127.0.0.1."""

    def __init__(self) -> None:
        import threading
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        handler = self._make_handler(BaseHTTPRequestHandler)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @staticmethod
    def _make_handler(base):  # noqa: ANN001
        import json as _json

        class Handler(base):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a: object) -> None:
                return

            def _send(self, payload: bytes, ctype: str) -> None:
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def do_GET(self) -> None:  # noqa: N802
                if self.path.rstrip("/").endswith("/models"):
                    body = {
                        "data": [
                            {
                                "id": "local-model",
                                "context_length": 4096,
                                "max_completion_tokens": 512,
                            }
                        ]
                    }
                    self._send(_json.dumps(body).encode(), "application/json")
                    return
                self.send_error(404)

            def do_POST(self) -> None:  # noqa: N802
                length = int(self.headers.get("Content-Length", 0) or 0)
                payload = _json.loads(self.rfile.read(length) or b"{}")
                if payload.get("stream"):
                    lines = [
                        'data: {"choices":[{"index":0,"delta":{"content":"hi"},"finish_reason":null}]}',
                        'data: {"choices":[{"index":0,"delta":{},"finish_reason":"stop"}],'
                        '"usage":{"prompt_tokens":2,"completion_tokens":1,"total_tokens":3}}',
                        "data: [DONE]",
                        "",
                    ]
                    self._send("\n\n".join(lines).encode(), "text/event-stream")
                    return
                body = {
                    "id": "chatcmpl-local",
                    "created": 1_700_000_000,
                    "model": payload.get("model", "local-model"),
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "hello from local"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 2, "completion_tokens": 1, "total_tokens": 3},
                }
                self._send(_json.dumps(body).encode(), "application/json")

        return Handler

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.server.shutdown()
        self.server.server_close()


def test_end_to_end_local_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path, catalog_entry: Dict[str, Any]
) -> None:
    """A catalog entry registered at runtime talks to a real HTTP endpoint."""
    monkeypatch.setenv(model_fetcher.CACHE_DIR_ENV, str(tmp_path))

    with _LocalHandler() as server:
        entry = dict(catalog_entry)
        entry["base_url"] = f"http://127.0.0.1:{server.port}/v1/chat/completions"
        entry["models_url"] = f"http://127.0.0.1:{server.port}/v1/models"
        catalog.register_custom_provider(entry)
        try:
            provider = unified.create_provider("unit-test-provider", api_key="unit-key")

            assert provider.get_models() == ["local-model"]
            assert provider.base_url.endswith("/v1/chat/completions")

            response = provider.chat.completions.create(
                model="local-model", messages=[{"role": "user", "content": "hi"}], stream=False
            )
            assert response.choices[0].message.content == "hello from local"

            chunks = list(
                provider.chat.completions.create(
                    model="local-model",
                    messages=[{"role": "user", "content": "hi"}],
                    stream=True,
                )
            )
            assert chunks[0].choices[0].delta.content == "hi"
            assert chunks[-1].choices[0].finish_reason == "stop"
        finally:
            assert catalog.unregister_custom_provider("unit-test-provider") is True
            unified._class_cache.pop("unit-test-provider", None)
