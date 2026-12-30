"""OpenAI-compatible provider for anonymous ChatGPT (chatgpt.com).

The anonymous web client uses a browser-only flow:

1. Load ``https://chatgpt.com/`` so Cloudflare issues its cookies.
2. ``POST /unauth-mweb/sentinel/chat-requirements/prepare`` with a device-config
   token to get the proof-of-work and Turnstile requirements.
3. Solve the proof-of-work (FNV-1a prefix match) and, when required, the
   Cloudflare Turnstile widget, then submit both to
   ``/unauth-mweb/sentinel/chat-requirements/finalize`` to get the
   ``chatRequirementsToken``.
4. ``POST /unauth-mweb/conversation/prepare`` to obtain a conduit token.
5. ``POST /unauth-mweb/conversation/updates`` and consume the NDJSON stream.

All of the above runs through :class:`llm4free.browser_requests.cdp.CDPSession`
so no request-signing or Turnstile reverse-engineering is required here.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple, Union

from llm4free.browser_requests.cdp import CDPSession
from llm4free.llm.base import (
    BaseChat,
    BaseCompletions,
    OpenAICompatibleProvider,
    SimpleModelList,
    Tool,
    ToolList,
)
from llm4free.llm.utils import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionMessage,
    Choice,
    ChoiceDelta,
    CompletionUsage,
    count_tokens,
    format_prompt,
    wait_for_page,
)

BOLD = "\033[1m"
RED = "\033[91m"
RESET = "\033[0m"

CHATGPT_BASE_URL = "https://chatgpt.com/"
DEFAULT_TIMEOUT = 180

# Console markers emitted by the in-page script.
_EVENT_PREFIX = "CGPT_EVENT:"
_ERROR_PREFIX = "CGPT_ERR:"
_DONE_MARKER = "CGPT_DONE"

# Reads only the console lines produced since the previous poll.
_CONSOLE_POLL_JS = (
    "(function(){"
    "var a=window.__llm4free_console||[];"
    "var i=window.__cgpt_cursor||0;"
    "window.__cgpt_cursor=a.length;"
    "return a.slice(i).join('\\n');"
    "})()"
)



# Persistent browser session (reused across turns).
_chatgpt_session = None
_chatgpt_session_lock = threading.Lock()
_chatgpt_initialized = False


async def _ensure_session() -> CDPSession:
    """Return a live persistent CDP session, creating one if needed."""
    global _chatgpt_session, _chatgpt_initialized
    if _chatgpt_session is not None and _chatgpt_initialized:
        try:
            await _chatgpt_session.get_title()
            return _chatgpt_session
        except Exception:
            try:
                await _chatgpt_session.close()
            except Exception:
                pass
            _chatgpt_session = None
            _chatgpt_initialized = False

    with _chatgpt_session_lock:
        if _chatgpt_session is not None and _chatgpt_initialized:
            try:
                await _chatgpt_session.get_title()
                return _chatgpt_session
            except Exception:
                try:
                    await _chatgpt_session.close()
                except Exception:
                    pass
                _chatgpt_session = None
                _chatgpt_initialized = False

        session = CDPSession(headless=True)
        await session.start()
        await session.navigate(CHATGPT_BASE_URL)
        await _wait_for_challenge(session)
        await session.install_console_capture()
        await session.evaluate_js("window.__cgpt_cursor = 0;")
        await session.evaluate_js("window.__llm4free_console = [];")
        _chatgpt_session = session
        _chatgpt_initialized = True
        return session


class ChatGPTReversed:
    """Lightweight facade over the anonymous ChatGPT browser flow.

    The upstream anonymous endpoint always serves ChatGPT's default model, so
    every entry in :attr:`AVAILABLE_MODELS` is accepted for API compatibility
    and routed to that default.
    """

    AVAILABLE_MODELS = [
        "auto",
        "GPT-6-free",
        "gpt-4o",
        "gpt-4o-mini",
        "gpt-4",
        "gpt-3.5-turbo",
        "o1",
        "o1-mini",
        "o3-mini",
        "chatgpt",
    ]

    def __init__(self, model: str = "auto", timeout: int = DEFAULT_TIMEOUT) -> None:
        """Initialize the reversed client.

        Args:
            model: Model name from :attr:`AVAILABLE_MODELS`. The anonymous
                endpoint serves its default model regardless of this value.
            timeout: Maximum seconds to wait for a complete answer.
        """
        if not model or model == "auto":
            self.model = "auto"
        elif model in self.AVAILABLE_MODELS:
            self.model = model
        else:
            # Be permissive for compatibility with other code expecting different names
            self.model = "auto"
        self.timeout = timeout

    def initialize(self) -> None:
        """Backwards-compatible no-op; the browser session is created lazily."""
        return None

    def complete(self, message: str, model: Optional[str] = None) -> str:
        """Return a complete answer for ``message``.

        Args:
            message: The user prompt.
            model: Optional model override.

        Returns:
            The assistant response as plain text.
        """
        selected_model = model or self.model
        if selected_model and selected_model not in self.AVAILABLE_MODELS and selected_model != "auto":
            selected_model = "auto"
        elif not selected_model:
            selected_model = "auto"
        return "".join(_stream_conversation(message, self.timeout))


def _build_prompt(messages: List[Dict[str, Any]]) -> str:
    """Flatten OpenAI-style messages into a single prompt for the web client."""
    if not messages:
        raise ValueError("ChatGPT requires at least one message")
    if len(messages) == 1 and messages[0].get("role") == "user":
        return str(messages[0].get("content") or "")
    return format_prompt(messages, include_system=True)


def _conversation_script(prompt: str) -> str:
    """Build the in-page script that performs the whole anonymous flow.

    The anonymous chat flow is driven by ChatGPT's Sentinel SDK, which now runs
    a three-step handshake:

    1. ``POST /unauth-mweb/sentinel/chat-requirements/prepare`` with a
       device-config token (``p``) returns ``proofofwork`` and ``turnstile``
       requirements plus a ``prepare_token``.
    2. Solve the proof-of-work (FNV-1a hash prefix match) and, when required,
       solve the Cloudflare Turnstile widget; submit both to
       ``/unauth-mweb/sentinel/chat-requirements/finalize`` to obtain the
       ``chatRequirementsToken``.
    3. ``POST /unauth-mweb/conversation/prepare`` (conduit token) and
       ``POST /unauth-mweb/conversation/updates`` (NDJSON stream).

    The old ``/backend-api/sentinel/chat-requirements`` gate now always answers
    ``force_login: true``, so it is no longer consulted.
    """
    script = r"""
(async () => {
  const log = (m) => console.log(m);
  const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
  try {
    const prompt = __PROMPT__;

    // ---------------------------------------------------------------- sentinel
    // FNV-1a 32-bit hash used by the proof-of-work difficulty check.
    const fnv = (e) => {
      let t = 0x811c9dc5;
      for (let n = 0; n < e.length; n++) {
        t ^= e.charCodeAt(n);
        t = Math.imul(t, 16777619) >>> 0;
      }
      t ^= t >>> 16;
      t = Math.imul(t, 0x85ebca6b) >>> 0;
      t ^= t >>> 13;
      t = Math.imul(t, 0xc2b2ae35) >>> 0;
      t ^= t >>> 16;
      return (t >>> 0).toString(16).padStart(8, '0');
    };
    const b64json = (v) => {
      const s = JSON.stringify(v);
      let bin = '';
      for (const ch of new TextEncoder().encode(s)) bin += String.fromCharCode(ch);
      return btoa(bin);
    };

    const sessionSeed = crypto.randomUUID();
    const buildConfig = () => {
      const scripts = Array.from(document.scripts || [])
        .map((x) => x.src)
        .filter(Boolean);
      return [
        screen.width + screen.height,
        String(new Date()),
        (performance.memory && performance.memory.jsHeapSizeLimit) || null,
        Math.random(),
        navigator.userAgent,
        scripts.length ? scripts[0] : null,
        document.documentElement.getAttribute('data-build'),
        navigator.language,
        (navigator.languages || []).join(',') || null,
        Math.random(),
        navigator.language,
        Object.keys(document)[0] || null,
        Object.keys(window)[0] || null,
        performance.now(),
        sessionSeed,
        0,
        navigator.hardwareConcurrency,
        performance.timeOrigin,
        Number('ai' in window),
        Number('createPRNG' in window),
        Number('cache' in window),
        Number('data' in window),
        Number('solana' in window),
        Number('dump' in window),
        Number('InstallTrigger' in window),
      ];
    };

    const cfg = buildConfig();
    const prep = await fetch('/unauth-mweb/sentinel/chat-requirements/prepare', {
      method: 'POST',
      credentials: 'include',
      headers: { 'content-type': 'application/json' },
      body: JSON.stringify({ p: 'gAAAAAC' + b64json(cfg) }),
    });
    if (!prep.ok) {
      log('CGPT_ERR:sentinel prepare ' + prep.status + ' ' + (await prep.text()).slice(0, 300));
      return;
    }
    const pj = await prep.json();
    if (pj.force_login) {
      log('CGPT_ERR:anonymous chat is disabled upstream (sentinel prepare force_login)');
      return;
    }

    // Solve the proof-of-work requirement.
    let powToken = null;
    const pow = pj.proofofwork;
    if (pow && pow.required) {
      const seed = pow.seed;
      const difficulty = pow.difficulty;
      const started = performance.now();
      for (let c = 0; c < 500000; c++) {
        cfg[3] = c;
        cfg[9] = Math.round(performance.now() - started);
        const ans = b64json(cfg);
        if (fnv(seed + ans).substring(0, difficulty.length) <= difficulty) {
          powToken = 'gAAAAAB' + ans + '~S';
          break;
        }
      }
      if (!powToken) {
        log('CGPT_ERR:sentinel proof-of-work unsolved');
        return;
      }
    }

    // The Sentinel SDK asks for a Cloudflare Turnstile token, but finalize
    // accepts the request without one, and solving the widget in headless
    // Chrome costs ~9s. So try finalize first without a token; only pay for
    // Turnstile if the server actually rejects that, and cache the token in
    // page storage so a rejected browser never pays twice.
    const TS_SITEKEY = '0x4AAAAAAASbHVR44GU82lOI';
    const TS_TTL_MS = 300000;
    const readCachedTs = () => {
      try {
        const raw = sessionStorage.getItem('__cgpt_ts_cache');
        if (!raw) return null;
        const c = JSON.parse(raw);
        if (c && c.token && (Date.now() - c.at) < TS_TTL_MS) return c.token;
      } catch (e) {}
      return null;
    };
    const writeCachedTs = (token) => {
      try {
        if (token) sessionStorage.setItem('__cgpt_ts_cache', JSON.stringify({ token, at: Date.now() }));
      } catch (e) {}
    };
    const solveTs = async () => {
      try {
        let ts = window.turnstile;
        if (!ts) {
          const cb = '__wb_' + Math.random().toString(36).slice(2);
          await new Promise((res) => {
            const el = document.createElement('script');
            const n = document.querySelector('script[data-csp-origin-constrained][nonce]');
            el.nonce = n ? n.nonce : '';
            window[cb] = () => res('loaded');
            el.src = 'https://challenges.cloudflare.com/turnstile/v0/api.js?onload=' + cb + '&render=explicit';
            el.onerror = () => res('err');
            document.head.appendChild(el);
            setTimeout(() => res('timeout'), 15000);
          });
          ts = window.turnstile;
        }
        if (!ts) return null;
        return await new Promise((resolve) => {
          const div = document.createElement('div');
          div.hidden = true;
          document.body.appendChild(div);
          let wid;
          const done = (v) => {
            try { if (wid !== undefined) ts.remove(wid); } catch (e) {}
            div.remove();
            resolve(v);
          };
          const to = setTimeout(() => done(null), 30000);
          wid = ts.render(div, {
            sitekey: TS_SITEKEY,
            execution: 'execute',
            callback: (t) => { clearTimeout(to); done(t); },
            'error-callback': () => { clearTimeout(to); done(null); },
          });
          try { ts.execute(wid); } catch (e) { clearTimeout(to); done(null); }
        });
      } catch (err) {
        log('CGPT_WARN:turnstile failed: ' + err);
        return null;
      }
    };

    // A cached token (if any) is free to include; a fresh solve is only done
    // after a rejection.
    let tsToken = readCachedTs();
    let fin = null;
    let fj = null;
    for (let attempt = 0; attempt < 2; attempt++) {
      const finalizeBody = { prepare_token: pj.prepare_token };
      if (powToken) finalizeBody.proofofwork = powToken;
      if (tsToken) finalizeBody.turnstile = tsToken;
      fin = await fetch('/unauth-mweb/sentinel/chat-requirements/finalize', {
        method: 'POST',
        credentials: 'include',
        headers: { 'content-type': 'application/json' },
        body: JSON.stringify(finalizeBody),
      });
      if (fin.ok) {
        fj = await fin.json();
        break;
      }
      // finalize rejected the request (most likely a missing/stale Turnstile
      // token): clear the cache, solve a fresh token if one is still needed,
      // and retry once.
      try { sessionStorage.removeItem('__cgpt_ts_cache'); } catch (e) {}
      if (attempt === 0 && pj.turnstile && pj.turnstile.required) {
        const fresh = await solveTs();
        if (fresh) {
          tsToken = fresh;
          writeCachedTs(fresh);
          continue;
        }
      }
      log('CGPT_ERR:sentinel finalize ' + fin.status + ' ' + (await fin.text()).slice(0, 300));
      return;
    }
    if (!fj) {
      log('CGPT_ERR:sentinel finalize failed');
      return;
    }
    if (fj.force_login) {
      log('CGPT_ERR:anonymous chat is disabled upstream (sentinel finalize force_login)');
      return;
    }
    const requirementsToken = fj.token;
    if (!requirementsToken) {
      log('CGPT_ERR:sentinel finalize returned no token');
      return;
    }

    // ------------------------------------------------------------ conversation
    const sessionId = crypto.randomUUID();
    const operationId = crypto.randomUUID();
    const timezone = Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
    const timezoneOffset = new Date().getTimezoneOffset();
    const contextual = JSON.stringify({
      app_name: 'chatgpt.com',
      has_web_push_capabilities: true,
      is_dark_mode: false,
      web_push_notification_permission: 'default',
      page_height: window.innerHeight,
      page_width: window.innerWidth,
      pixel_ratio: window.devicePixelRatio || 1,
      screen_height: window.screen.height,
      screen_width: window.screen.width,
      time_since_loaded: Math.round(performance.now() / 1000),
    });
    const conversationState = JSON.stringify({
      messages: [],
      parentMessageId: 'client-created-root',
      safety: { dismissedInterventionIds: [] },
      userMessageCount: 0,
    });
    const retryOwner = JSON.stringify({ mode: 'anonymous', sessionEpoch: null });

    const prepareBody = new URLSearchParams({
      conversationRetryOwner: retryOwner,
      conversationState: conversationState,
      clientContextualInfo: contextual,
      timezone: timezone,
      timezoneOffsetMinutes: String(timezoneOffset),
    });
    const cprep = await fetch(
      '/unauth-mweb/conversation/prepare?lightweight_authenticated=0',
      {
        method: 'POST',
        credentials: 'include',
        headers: {
          'content-type': 'application/x-www-form-urlencoded;charset=UTF-8',
          'oai-session-id': sessionId,
          'x-web-mobile-prepare-state': 'none',
          'x-web-mobile-prepare-reason': 'context_change',
        },
        body: prepareBody.toString(),
      }
    );
    if (!cprep.ok) {
      log('CGPT_ERR:prepare ' + cprep.status + ' ' + (await cprep.text()).slice(0, 300));
      return;
    }
    const prepared = await cprep.json();

    const updatesBody = new URLSearchParams({
      conversationState: conversationState,
      messageMetadata: '',
      'oai-session-id': sessionId,
      imageAttachments: '[]',
      pendingImageUploads: '[]',
      prompt: prompt,
      clientContextualInfo: contextual,
      imageSaveData: 'off',
      imageEffectiveType: '4g',
      timezone: timezone,
      timezoneOffsetMinutes: String(timezoneOffset),
      conversationRetryOwner: retryOwner,
      workOrigin: '',
      workModel: '',
      workEffort: '',
      workTier: '',
      assistantMessageId: 'pending-' + crypto.randomUUID(),
      userMessageId: crypto.randomUUID(),
      chatRequirementsToken: requirementsToken,
      proofToken: powToken || '',
      turnstileToken: tsToken || '',
      telemetryToken: '',
      timingToken: '[1,null]',
    });
    const updates = await fetch(
      '/unauth-mweb/conversation/updates?lightweight_authenticated=0&operationId=' + operationId,
      {
        method: 'POST',
        credentials: 'include',
        headers: {
          accept: 'application/vnd.openai.conversation-source+ndjson',
          'content-type': 'application/x-www-form-urlencoded;charset=UTF-8',
          'oai-session-id': sessionId,
          'x-conduit-token': prepared.conduit_token || '',
          'x-oai-turn-trace-id': crypto.randomUUID(),
          'x-web-mobile-prepare-state': 'success',
          'x-web-mobile-conversation-renderer': 'octane',
          'x-web-mobile-conversation-source': '2',
          'x-web-mobile-conversation-stream-protocol': '2',
          'x-openai-beacon-google-auth': '1',
        },
        body: updatesBody.toString(),
      }
    );
    if (!updates.ok) {
      log('CGPT_ERR:updates ' + updates.status + ' ' + (await updates.text()).slice(0, 300));
      return;
    }

    const reader = updates.body.getReader();
    const decoder = new TextDecoder();
    let buffer = '';
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const lines = buffer.split('\n');
      buffer = lines.pop() || '';
      for (const line of lines) {
        if (line.trim()) {
          // The updates stream wraps a diagnostic event when the upstream turn
          // is rejected; surface it as a hard error instead of silently
          // finishing with no text.
          try {
            const ev = JSON.parse(line);
            if (ev && ev.type === 'diagnostic' && ev.kind === 'source_submission_unavailable') {
              log('CGPT_ERR:upstream rejected the turn (' + (ev.payload || '') + ')');
              return;
            }
          } catch (e) {}
          log('CGPT_EVENT:' + line);
        }
      }
    }
    if (buffer.trim()) log('CGPT_EVENT:' + buffer);
    log('CGPT_DONE');
  } catch (err) {
    log('CGPT_ERR:' + (err && err.stack ? err.stack : String(err)));
  }
})();
"""
    return script.replace("__PROMPT__", json.dumps(prompt))


def _extract_text(payload: Dict[str, Any]) -> Optional[Tuple[str, str]]:
    """Extract text from one NDJSON conversation event.

    Args:
        payload: A decoded event from the conversation source stream.

    Returns:
        ``("cumulative", text)`` when the event carries the full message so
        far, ``("delta", text)`` when it carries only a new fragment, or
        ``None`` when the event has no assistant text.
    """
    if payload.get("type") != "content":
        return None
    dil = payload.get("dil")
    if isinstance(dil, dict):
        constants = dil.get("constants")
        if isinstance(constants, dict):
            parts: list[str] = []
            for key in sorted(
                constants, key=lambda k: int(k) if str(k).isdigit() else str(k)
            ):
                value = constants.get(key)
                if isinstance(value, str):
                    parts.append(value)
            if parts:
                return "cumulative", "".join(parts)
    markdown = payload.get("markdown")
    if isinstance(markdown, str) and markdown:
        return "delta", markdown
    return None


async def _wait_for_challenge(session: CDPSession, attempts: int = 15) -> None:
    """Wait for a Cloudflare interstitial to clear, nudging Turnstile if needed."""
    for _ in range(attempts):
        try:
            title = await session.get_title()
        except Exception:
            title = ""
        if "just a moment" not in (title or "").lower():
            return
        try:
            await session.bypass_turnstile()
        except Exception:
            pass
        # Wait on the page side for the interstitial to clear instead of a fixed sleep.
        await wait_for_page(
            session,
            '"just a moment" not in (document.title || "").toLowerCase()',
            timeout=2.0,
        )


async def _run_browser(
    prompt: str,
    timeout: int,
    output: "queue.Queue[Tuple[str, Optional[str]]]",
) -> None:
    """Run the browser conversation and push deltas onto ``output``.

    Args:
        prompt: Flattened user prompt.
        timeout: Maximum seconds to wait for the stream to finish.
        output: Queue receiving ``("delta", text)``, ``("error", message)``
            and ``("done", None)`` items.
    """
    session = await _ensure_session()
    try:
        await session.evaluate_js("window.__cgpt_cursor = 0;")
        await session.evaluate_js("window.__llm4free_console = [];")
        await session.evaluate_js_stdin(_conversation_script(prompt))

        deadline = time.time() + timeout
        current = ""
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
                    raw = line[len(_EVENT_PREFIX) :]
                    try:
                        event = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    extracted = _extract_text(event)
                    if extracted is None:
                        continue
                    mode, text = extracted
                    if mode == "cumulative":
                        if text.startswith(current):
                            delta = text[len(current) :]
                        else:
                            delta = text
                        current = text
                    else:
                        delta = text
                        current += text
                    if delta:
                        output.put(("delta", delta))
            # Page-side wait for more console output instead of a fixed sleep.
            await wait_for_page(
                session,
                "(window.__llm4free_console||[]).length > " +
                "window.__cgpt_cursor",
                timeout=0.5,
            )

        output.put(("error", f"timed out after {timeout}s waiting for ChatGPT"))
    except Exception as exc:
        output.put(("error", str(exc)))
        # Reset session on error so the next turn gets a fresh browser.
        global _chatgpt_session, _chatgpt_initialized
        if _chatgpt_session:
            try:
                await _chatgpt_session.close()
            except Exception:
                pass
            _chatgpt_session = None
            _chatgpt_initialized = False


def _stream_conversation(prompt: str, timeout: int = DEFAULT_TIMEOUT) -> Generator[str, None, None]:
    """Yield assistant text deltas produced by a browser conversation.

    Retries once with a fresh browser session if the first attempt fails,
    since a dead CDP session should not permanently break the provider.
    """
    last_error = ""
    for attempt in range(2):
        output: "queue.Queue[Tuple[str, Optional[str]]]" = queue.Queue()

        def worker() -> None:
            try:
                asyncio.run(_run_browser(prompt, timeout, output))
            except Exception as exc:  # pragma: no cover - defensive
                output.put(("error", str(exc)))

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()

        try:
            while True:
                try:
                    kind, value = output.get(timeout=timeout + 60)
                except queue.Empty as exc:
                    raise IOError("ChatGPT browser request timed out") from exc
                if kind == "delta" and value:
                    yield value
                elif kind == "error":
                    last_error = value or "unknown error"
                    break  # exit inner loop to retry
                elif kind == "done":
                    return
        except IOError:
            last_error = "ChatGPT browser request timed out"
            break

        # Reset the persistent session and retry once.
        global _chatgpt_session, _chatgpt_initialized
        _chatgpt_session = None
        _chatgpt_initialized = False
        if attempt == 0:
            continue
        raise IOError(f"ChatGPT request failed: {last_error}")


class Completions(BaseCompletions):
    def __init__(self, client: "ChatGPT") -> None:
        self._client = client

    def create(
        self,
        *,
        model: str,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: ToolList = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion using the anonymous ChatGPT web client.

        Args:
            model: Model name (all names route to the anonymous default model).
            messages: OpenAI-style conversation messages.
            max_tokens: Ignored by the anonymous endpoint.
            stream: Return a chunk generator when ``True``.
            temperature: Ignored by the anonymous endpoint.
            top_p: Ignored by the anonymous endpoint.
            tools: Ignored here; enabled through the base provider's XML loop.
            tool_choice: Ignored by the anonymous endpoint.
            timeout: Maximum seconds to wait for the answer.
            proxies: Ignored; configure the browser network instead.
            **kwargs: Extra parameters accepted for interface compatibility.

        Returns:
            A :class:`ChatCompletion` or a generator of
            :class:`ChatCompletionChunk` objects.
        """
        del max_tokens, temperature, top_p, tools, tool_choice, proxies, kwargs
        if model not in ChatGPTReversed.AVAILABLE_MODELS and model != "auto":
            model = "auto"
        elif model == "auto":
            model = "auto"
        prompt = _build_prompt(messages)
        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())
        actual_timeout = timeout or self._client.timeout

        if stream:
            return self._create_streaming(request_id, created_time, model, prompt, actual_timeout)
        return self._create_non_streaming(
            request_id, created_time, model, messages, prompt, actual_timeout
        )

    def _create_streaming(
        self,
        request_id: str,
        created_time: int,
        model: str,
        prompt: str,
        timeout: int,
    ) -> Generator[ChatCompletionChunk, None, None]:
        """Yield OpenAI-compatible chunks as the browser stream arrives."""
        for delta_text in _stream_conversation(prompt, timeout):
            yield ChatCompletionChunk(
                id=request_id,
                choices=[
                    Choice(
                        index=0,
                        delta=ChoiceDelta(content=delta_text, role="assistant"),
                        finish_reason=None,
                    )
                ],
                created=created_time,
                model=model,
            )
        yield ChatCompletionChunk(
            id=request_id,
            choices=[
                Choice(index=0, delta=ChoiceDelta(content=None), finish_reason="stop")
            ],
            created=created_time,
            model=model,
        )

    def _create_non_streaming(
        self,
        request_id: str,
        created_time: int,
        model: str,
        messages: List[Dict[str, Any]],
        prompt: str,
        timeout: int,
    ) -> ChatCompletion:
        """Collect the browser stream into a single completion object."""
        content = "".join(_stream_conversation(prompt, timeout))
        prompt_tokens = count_tokens(format_prompt(messages))
        completion_tokens = count_tokens(content)
        usage = CompletionUsage(
            prompt_tokens=prompt_tokens,
            completion_tokens=completion_tokens,
            total_tokens=prompt_tokens + completion_tokens,
        )
        return ChatCompletion(
            id=request_id,
            choices=[
                Choice(
                    index=0,
                    message=ChatCompletionMessage(role="assistant", content=content),
                    finish_reason="stop",
                )
            ],
            created=created_time,
            model=model,
            usage=usage,
        )


class Chat(BaseChat):
    def __init__(self, client: "ChatGPT") -> None:
        self.completions = Completions(client)


class ChatGPT(OpenAICompatibleProvider):
    """OpenAI-compatible client for anonymous ChatGPT.

    Usage:
        client = ChatGPT()
        response = client.chat.completions.create(
            model="auto",
            messages=[{"role": "user", "content": "Hello!"}],
        )
        print(response.choices[0].message.content)
    """

    required_auth = False
    default_model = "auto"
    # Anonymous chat is open again: the Sentinel handshake is
    # prepare -> solve proof-of-work/turnstile -> finalize, then the
    # unauth-mweb conversation prepare/updates endpoints.
    working = True

    def __init__(
        self,
        api_key: Optional[str] = None,
        tools: Optional[List[Tool]] = None,
        proxies: Optional[Dict[str, str]] = None,
        timeout: int = DEFAULT_TIMEOUT,
    ) -> None:
        """Initialize the ChatGPT client.

        Args:
            api_key: Unused; included for interface compatibility.
            tools: Optional list of tools registered with the provider.
            proxies: Unused; the browser handles its own networking.
            timeout: Maximum seconds to wait for a complete answer.
        """
        super().__init__(api_key=api_key, tools=tools, proxies=proxies)
        self.timeout = timeout
        self.chat = Chat(self)

    @property
    def AVAILABLE_MODELS(self) -> List[str]:
        return ChatGPTReversed.AVAILABLE_MODELS

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        """Return the model names accepted by this provider."""
        del api_key
        return list(ChatGPTReversed.AVAILABLE_MODELS)

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(self.AVAILABLE_MODELS)


if __name__ == "__main__":
    from rich import print
    from llm4free.AIutel import timeIt
    client = ChatGPT()
    @timeIt
    def main():
        response = client.chat.completions.create(
            model="GPT-6-free",
            messages=[
                {"role": "user", "content": "How many r are in strawberry? Answer briefly."}
            ],
            stream=True,
        )
        for chunk in response:
            if chunk.choices and chunk.choices[0].delta.content:
                print(chunk.choices[0].delta.content, end="", flush=True)
        print()
    main()