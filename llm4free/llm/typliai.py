"""Typli AI provider (https://typli.ai), browser-driven.

Reverse-engineered from live traffic:

* ``POST /api/chat2`` is protected by Vercel's firewall: a plain HTTP client
  gets ``403 {"error":{"code":"403","message":"Forbidden"}}`` no matter which
  headers or TLS fingerprint it presents, while a real Chrome session passes.
* The call needs the page's ``<meta name="csrf-token">`` value echoed in the
  ``x-csrf-token`` header, plus a ``sessionId`` from ``GET /api/sessions``.
* The body carries UI-style messages:
  ``{"sessionId": ..., "modelId": ..., "messages": [{"id", "role", "parts":
  [{"type": "text", "text": ...}]}], "trigger": "submit-message"}``.
* Replies stream AI-SDK events: ``data: {"type":"text-delta","delta":"OK"}``
  and terminate with ``data: [DONE]``.

Because the firewall decision is browser-only, the request is issued from
inside the page and its events are relayed through console logging.
"""

import asyncio
import json
import queue
import threading
import time
import uuid
from typing import Any, Dict, Generator, Iterable, List, Optional

from llm4free.browser_requests.cdp import CDPSession

from llm4free.llm.base import (
    BaseChat,
    BrowserStreamCompletions,
    OpenAICompatibleProvider,
    SimpleModelList,
)
from llm4free.llm.utils import wait_for_page

CHAT_PAGE_URL = "https://typli.ai/ai-chat"
CHAT_API = "/api/chat2"
SESSIONS_API = "/api/sessions"

_EVENT_PREFIX = "TYPLI_EVENT:"
_ERROR_PREFIX = "TYPLI_ERR:"
_DONE_MARKER = "TYPLI_DONE"

_CONSOLE_POLL_JS = (
    "(function(){"
    "var a=window.__llm4free_console||[];"
    "var i=window.__typli_cursor||0;"
    "window.__typli_cursor=a.length;"
    "return a.slice(i).join('\\n');"
    "})()"
)

# Persistent session (browser start-up dominates the request latency).
_typli_session: Optional[CDPSession] = None
_typli_session_lock = threading.Lock()
_typli_initialized = False


async def _ensure_session() -> CDPSession:
    """Return a live CDP session parked on the Typli chat page."""
    global _typli_session, _typli_initialized
    if _typli_session is not None and _typli_initialized:
        try:
            await _typli_session.get_title()
            return _typli_session
        except Exception:
            try:
                await _typli_session.close()
            except Exception:
                pass
            _typli_session = None
            _typli_initialized = False

    with _typli_session_lock:
        session = CDPSession(headless=True)
        await session.start()
        await session.navigate(CHAT_PAGE_URL)
        await session.install_console_capture()
        await session.evaluate_js("window.__llm4free_console = []; window.__typli_cursor = 0;")
        _typli_session = session
        _typli_initialized = True
        return session


def _build_script(messages: List[Dict[str, Any]], model: str) -> str:
    """Build the in-page script that posts a chat turn and logs its events."""
    ui_messages: List[Dict[str, Any]] = []
    system_parts: List[str] = []
    for message in messages:
        role = message.get("role", "user")
        content = message.get("content", "")
        if isinstance(content, list):
            content = "\n".join(
                part.get("text", "")
                for part in content
                if isinstance(part, dict) and part.get("type") == "text"
            )
        content = content if isinstance(content, str) else str(content)
        if role == "system":
            system_parts.append(content)
            continue
        if role not in ("user", "assistant"):
            continue
        ui_messages.append(
            {
                "id": uuid.uuid4().hex[:12],
                "role": role,
                "parts": [{"type": "text", "text": content}],
            }
        )
    if system_parts and ui_messages and ui_messages[0]["role"] == "user":
        prefix = "\n\n".join(system_parts)
        ui_messages[0]["parts"][0]["text"] = f"{prefix}\n\n{ui_messages[0]['parts'][0]['text']}"

    body = {
        "sessionId": None,
        "modelId": model,
        "imageModelId": None,
        "imageResolution": None,
        "imageAspectRatio": None,
        "id": uuid.uuid4().hex,
        "messages": ui_messages,
        "trigger": "submit-message",
    }

    return f"""
(async () => {{
  const body = {json.dumps(body)};
  const log = (m) => console.log(m);
  try {{
    const meta = document.querySelector('meta[name="csrf-token"]');
    const csrf = meta ? meta.getAttribute('content') : null;
    if (!csrf) {{
      log('{_ERROR_PREFIX}no csrf-token meta on the page');
      return;
    }}
    if (!window.__typli_session) {{
      const s = await fetch('{SESSIONS_API}', {{
        headers: {{'Content-Type': 'application/json', 'x-csrf-token': csrf}}
      }});
      if (s.ok) {{
        const d = await s.json();
        window.__typli_session = d.id || d.sessionId || null;
      }}
    }}
    body.sessionId = window.__typli_session;

    const resp = await fetch('{CHAT_API}', {{
      method: 'POST',
      headers: {{'content-type': 'application/json', 'x-csrf-token': csrf}},
      body: JSON.stringify(body)
    }});
    if (!resp.ok) {{
      log('{_ERROR_PREFIX}' + resp.status + ' ' + (await resp.text()).slice(0, 300));
      return;
    }}
    const reader = resp.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {{
      const {{done, value}} = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, {{stream: true}});
      const lines = buffer.split('\\n');
      buffer = lines.pop() || '';
      for (const line of lines) {{
        if (line.trim()) log('{_EVENT_PREFIX}' + line);
      }}
    }}
    if (buffer.trim()) log('{_EVENT_PREFIX}' + buffer);
    log('{_DONE_MARKER}');
  }} catch (err) {{
    log('{_ERROR_PREFIX}' + (err && err.stack ? err.stack : String(err)));
  }}
}})();
"""


def _content_from_event(event: Dict[str, Any]) -> Optional[str]:
    """Return the text an AI-SDK event contributes, if any."""
    event_type = event.get("type", "")
    if event_type == "error" or event.get("error"):
        raise IOError(
            f"TypliAI stream error: {event.get('errorText') or event.get('error') or event}"
        )
    if event_type == "text-delta" and isinstance(event.get("delta"), str):
        return event["delta"]
    return None


async def _run_browser(
    messages: List[Dict[str, Any]],
    model: str,
    timeout: int,
    output: "queue.Queue",
) -> None:
    try:
        session = await _ensure_session()
        await session.evaluate_js("window.__typli_cursor = 0;")
        await session.evaluate_js_stdin(_build_script(messages, model))

        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                chunk = await session.evaluate_js(_CONSOLE_POLL_JS)
            except Exception:
                await wait_for_page(
                    session, "document.readyState === 'complete'", timeout=0.5
                )
                continue
            if isinstance(chunk, str) and chunk:
                for line in chunk.split("\n"):
                    if not line:
                        continue
                    if line.startswith(_ERROR_PREFIX):
                        output.put(("error", line[len(_ERROR_PREFIX) :].strip()))
                        return
                    if line.startswith(_DONE_MARKER):
                        output.put(("done", None))
                        return
                    if not line.startswith(_EVENT_PREFIX):
                        continue
                    raw = line[len(_EVENT_PREFIX) :].strip()
                    if not raw or raw.startswith(("event:", ":")):
                        continue
                    if raw.startswith("data:"):
                        raw = raw[5:].strip()
                    if not raw or raw == "[DONE]":
                        continue
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    text = _content_from_event(event)
                    if text:
                        output.put(("delta", text))
            await wait_for_page(
                session,
                "(window.__llm4free_console||[]).length > window.__typli_cursor",
                timeout=0.5,
            )

        output.put(("error", f"timed out after {timeout}s waiting for TypliAI"))
    except Exception as exc:
        output.put(("error", str(exc)))
        global _typli_session, _typli_initialized
        if _typli_session:
            try:
                await _typli_session.close()
            except Exception:
                pass
            _typli_session = None
            _typli_initialized = False


def _stream_conversation(
    messages: List[Dict[str, Any]], model: str, timeout: int = 180
) -> Generator[str, None, None]:
    """Yield text deltas for one chat turn."""
    output: "queue.Queue" = queue.Queue()

    def worker() -> None:
        try:
            asyncio.run(_run_browser(messages, model, timeout, output))
        except Exception as exc:
            output.put(("error", str(exc)))

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    produced = False
    while True:
        try:
            kind, value = output.get(timeout=timeout + 60)
        except queue.Empty:
            raise IOError("TypliAI request timed out")
        if kind == "delta":
            produced = True
            yield value
        elif kind == "error":
            raise IOError(f"TypliAI request failed: {value}")
        else:
            if not produced:
                raise IOError("TypliAI request failed: empty response")
            return


class Completions(BrowserStreamCompletions):
    def create(
        self,
        *,
        model: str = "openai/gpt-4o-mini",
        messages: List[Dict[str, str]],
        **kwargs: Any,
    ) -> Any:
        self._client._active_model = model
        return super().create(model=model, messages=messages, **kwargs)

    def _stream_conversation(
        self, messages: List[Dict[str, Any]], timeout: int
    ) -> Iterable[str]:
        return _stream_conversation(
            messages, getattr(self._client, "_active_model", None) or DEFAULT_MODEL, timeout
        )


class Chat(BaseChat):
    def __init__(self, client: "TypliAI"):
        self.completions = Completions(client)


class TypliAI(OpenAICompatibleProvider):
    """OpenAI-compatible client for Typli AI."""

    required_auth = False
    timeout = 180

    AVAILABLE_MODELS = [
        "openai/gpt-4o-mini",
        "openai/gpt-5.4-pro",
        "openai/gpt-5.6-terra-pro",
        "openai/gpt-5.5-pro",
        "openai/gpt-6-astra-pro",
        "openai/gpt-5.6-sol-pro",
        "openai/gpt-5.6-luna-pro",
        "google/gemini-3.1-flash-lite",
        "google/gemini-3.8-flash-pro",
        "google/gemini-3.1-pro",
        "anthropic/claude-fable-5-1-pro",
        "anthropic/claude-opus-5-5-pro",
        "anthropic/claude-opus-5-pro",
        "anthropic/claude-sonnet-5-5-pro",
        "anthropic/claude-sonnet-5-pro",
        "anthropic/claude-opus-4-8-pro",
        "anthropic/claude-sonnet-4-6-pro",
        "xai/grok-4.6-pro",
        "xai/grok-4.5-pro",
        "deepseek/deepseek-v4-1-flash-pro",
        "moonshotai/kimi-k3-pro",
        "alibaba/qwen-3.8-max-pro",
    ]

    def __init__(
        self,
        timeout: int = 180,
        proxies: Optional[dict] = None,
        browser: str = "chrome",
    ):
        super().__init__(proxies=proxies)
        del browser
        self.timeout = timeout
        self.proxies = proxies or {}
        self._active_model = self.AVAILABLE_MODELS[0]
        self.chat = Chat(self)

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


DEFAULT_MODEL = TypliAI.AVAILABLE_MODELS[0]


if __name__ == "__main__":
    client = TypliAI()
    print(f"Available models: {client.models.list()}")
    response = client.chat.completions.create(
        model="openai/gpt-4o-mini",
        messages=[{"role": "user", "content": "Hello! How are you?"}],
    )
    print(response.choices[0].message.content if response.choices[0].message else "")
