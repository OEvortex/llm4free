"""GPT.me (https://gpt.me/chat) provider — no API key, no account.

Reverse-engineered from the site's own chat client
(``/assets/chat/core.js`` + ``chat.js``), which talks to the same-origin
proxy ``POST /api/chat`` and speaks OpenAI-style SSE back.

Equivalent curl command (streaming, SSE response)::

    curl -N -X POST "https://gpt.me/api/chat" \\
      -H "Content-Type: application/json" \\
      -H "Accept: text/event-stream" \\
      -H "Referer: https://gpt.me/chat" \\
      -H "User-Agent: Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36" \\
      -d '{"model": "gpt-6-luna", "role": "", "messages": [{"role": "user", "content": "Hello!"}]}'
    # Response: text/event-stream; data: {"credits": 4, "bonus": "locked"}, then
    # OpenAI-shaped chat.completion.chunk deltas ending in data: [DONE]

Auth: none. The free allowance (5 messages/day per IP, +5 bonus via
``POST /api/chat?unlock=1``) is enforced server-side, so calls simply start
failing with a ``limit`` error once it is spent. ``GET /api/chat?credits=1``
reports the remainder without spending anything.

Payload quirks of the upstream API:

* ``messages`` must not contain system messages — the system prompt goes in
  the separate ``role`` field (server-side system text is written for you),
  truncated to 2000 chars.
* Only the newest messages fitting in 10000 chars are sent (latest user
  message always kept), at most 2 images, image parts as ``image_url``.
* ``gpt-6-sol`` is listed by the site but locked: the API refuses it with
  ``403 {"error": {"code": "model_locked", ...}}`` and spends nothing.
"""

from __future__ import annotations

import json
import time
import uuid
from typing import Any, Dict, Generator, List, Optional, Tuple, cast

from llm4free.llm.base import (
    BaseChat,
    BaseCompletions,
    OpenAICompatibleProvider,
    SimpleModelList,
)
from llm4free.llm.utils import (
    ChatCompletion,
    ChatCompletionChunk,
    ChatCompletionMessage,
    Choice,
    ChoiceDelta,
    CompletionUsage,
    count_tokens,
)

BASE_URL = "https://gpt.me"
API_ENDPOINT = f"{BASE_URL}/api/chat"

DEFAULT_MODEL = "gpt-6-luna"
THINK_MODEL = "gpt-6-1-terra"
LOCKED_MODEL = "gpt-6-sol"

# Canonical model id -> upstream model id (as reported in stream chunks).
MODELS = {
    "gpt-6-luna": "openai/gpt-6-luna",
    "gpt-6-1-terra": "openai/gpt-6.1-terra",
    "gpt-6-sol": "openai/gpt-6-sol",
}
AVAILABLE_MODELS = ["gpt-6-luna", "gpt-6-1-terra"]

# Mirrors core.js: alias -> canonical key.
_ALIASES = {
    "luna": "gpt-6-luna",
    "terra": "gpt-6-1-terra",
    "sol": "gpt-6-sol",
    "gpt-6-1-luna": "gpt-6-luna",
    "gpt-6-terra": "gpt-6-1-terra",
}

CONTEXT_CHARS = 10000
ROLE_CHARS = 2000
MAX_IMAGES = 2
DEFAULT_TIMEOUT = 180

_USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/138.0.0.0 Safari/537.36"
)


def _model_key(value: Any) -> Optional[str]:
    """Resolve a model name/alias to its canonical key (mirrors core.js)."""
    if not isinstance(value, str) or not value:
        return None
    if value in MODELS:
        return value
    s = value.lower().strip()
    if s.startswith("openai/"):
        s = s[len("openai/") :]
    # "gpt-6.1-terra" / "GPT-6.1 Terra" / "gpt_6.1_terra" -> "gpt-6-1-terra"
    s = "-".join(
        part for part in s.replace("_", "-").replace(".", "-").replace(" ", "-").split("-") if part
    )
    if s in MODELS:
        return s
    return _ALIASES.get(s)


def _content_to_text(content: Any) -> str:
    """Flatten message content (str or OpenAI content parts) to plain text."""
    if isinstance(content, str):
        return content
    if isinstance(content, dict):
        return str(content.get("text") or "")
    if isinstance(content, list):
        parts: List[str] = []
        for part in content:
            if isinstance(part, dict) and part.get("type") == "text":
                parts.append(str(part.get("text") or ""))
            elif isinstance(part, str):
                parts.append(part)
        return "".join(parts)
    return str(content or "")


def _has_image_part(content: Any) -> bool:
    return isinstance(content, list) and any(
        isinstance(part, dict) and part.get("type") == "image_url" for part in content
    )


def _strip_image_parts(content: Any) -> Any:
    """Drop image_url parts, keeping the text (or an ``[image]`` marker)."""
    if not isinstance(content, list):
        return content
    parts = [
        part for part in content if not (isinstance(part, dict) and part.get("type") == "image_url")
    ]
    if parts:
        return parts
    return "[image]"


def _split_system(messages: List[Dict[str, Any]]) -> Tuple[str, List[Dict[str, Any]]]:
    """Split system messages into the upstream ``role`` field.

    Returns ``(role_text, conversation)`` where conversation holds only
    user/assistant messages (tool results are rendered as user text, like
    the site's own context builder does for image-less turns).
    """
    system_parts: List[str] = []
    conversation: List[Dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        content = message.get("content")
        if role == "system":
            text = _content_to_text(content)
            if text:
                system_parts.append(text)
        elif role == "tool":
            text = _content_to_text(content)
            conversation.append({"role": "user", "content": text})
        elif role in ("user", "assistant"):
            conversation.append({"role": role, "content": content})
    return "\n\n".join(system_parts)[:ROLE_CHARS], conversation


def _build_context(conversation: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Newest messages fitting in CONTEXT_CHARS (latest user always kept).

    Mirrors ``buildContext`` in core.js: at most MAX_IMAGES image parts are
    sent, further images degrade to their text / ``[image]`` marker.
    """
    msgs = [
        m
        for m in conversation
        if _content_to_text(m.get("content")).strip() or _has_image_part(m.get("content"))
    ]
    out: List[Dict[str, Any]] = []
    total = 0
    n_images = 0
    for message in reversed(msgs):
        content = message.get("content")
        text = _content_to_text(content)
        if out and total + len(text) > CONTEXT_CHARS:
            break
        total += len(text)
        if message.get("role") == "user" and _has_image_part(content):
            if n_images < MAX_IMAGES:
                n_images += 1
                out.insert(0, {"role": "user", "content": content})
            else:
                out.insert(0, {"role": "user", "content": _strip_image_parts(content)})
            continue
        out.insert(0, {"role": message.get("role", "user"), "content": content})
    while len(out) > 1 and out[0].get("role") != "user":
        out.pop(0)
    return out


class Completions(BaseCompletions):
    def __init__(self, client: "GPTMe"):
        self._client = client

    def create(
        self,
        *,
        model: str = DEFAULT_MODEL,
        messages: List[Dict[str, Any]],
        max_tokens: Optional[int] = None,
        stream: bool = False,
        temperature: Optional[float] = None,
        top_p: Optional[float] = None,
        tools: Optional[List[Any]] = None,
        tool_choice: Optional[Any] = None,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion via POST https://gpt.me/api/chat (SSE)."""
        if not messages:
            raise ValueError("GPTMe requires at least one message")

        canonical = _model_key(model) if model else DEFAULT_MODEL
        if canonical is None:
            raise ValueError(
                f"Unknown GPTMe model {model!r}. Available: {', '.join(AVAILABLE_MODELS)}"
            )
        if canonical == LOCKED_MODEL:
            # Upstream refuses this with 403 model_locked and spends nothing.
            raise IOError(
                "GPTMe model 'gpt-6-sol' is available in our app, not in this chat "
                "(upstream error: model_locked)"
            )

        role_text, conversation = _split_system(messages)
        role_override = kwargs.pop("role", None)
        if isinstance(role_override, str) and role_override:
            role_text = (role_override + "\n\n" + role_text).strip()[:ROLE_CHARS]
        ctx = _build_context(conversation)
        if not ctx:
            raise ValueError("GPTMe requires at least one user or assistant message")

        payload: Dict[str, Any] = {
            "model": canonical,
            "role": role_text,
            "messages": ctx,
        }
        headers = {
            "Accept": "text/event-stream",
            "Content-Type": "application/json",
            "Origin": BASE_URL,
            "Referer": f"{BASE_URL}/chat",
            "User-Agent": _USER_AGENT,
        }

        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())

        request_kwargs: Dict[str, Any] = {
            "headers": headers,
            "json": payload,
            "timeout": timeout or self._client.timeout,
            "stream": True,
        }
        if proxies:
            request_kwargs["proxies"] = cast(Any, proxies)

        try:
            resp = self._client.session.post(API_ENDPOINT, **request_kwargs)
        except Exception as e:
            raise IOError(f"GPTMe request failed: {e}") from e

        if resp.status_code != 200:
            raise IOError(self._error_message(resp))

        if stream:
            return self._create_stream(resp, request_id, created_time, canonical)
        return self._create_non_stream(resp, request_id, created_time, canonical, ctx)

    def _error_message(self, resp: Any) -> str:
        """Build an IOError message from an upstream JSON error body."""
        code = ""
        message = ""
        try:
            data = resp.json()
        except Exception:
            data = None
        if isinstance(data, dict):
            self._client._store_credits(data.get("credits"), data.get("bonus"))
            error = data.get("error")
            if isinstance(error, dict):
                code = str(error.get("code") or "")
                message = str(error.get("message") or "")
            elif isinstance(error, str):
                message = error
        detail = message or (resp.text[:400] if getattr(resp, "text", None) else "")
        suffix = f" [{code}]" if code else ""
        return f"GPTMe request failed: http {resp.status_code}{suffix} {detail}".strip()

    def _parse_sse(self, resp: Any) -> Generator[Tuple[str, Any], None, None]:
        """Yield ("content", piece) / ("usage", usage) events from the SSE body."""
        for raw_line in resp.iter_lines(decode_unicode=True):
            if not raw_line:
                continue
            line = (
                raw_line.decode("utf-8", "ignore") if isinstance(raw_line, bytes) else str(raw_line)
            )
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if not payload:
                continue
            if payload == "[DONE]":
                break
            try:
                data = json.loads(payload)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue

            if "credits" in data and "choices" not in data:
                self._client._store_credits(data.get("credits"), data.get("bonus"))
                continue

            error = data.get("error")
            if error:
                if isinstance(error, dict):
                    msg = str(error.get("message") or "API error")
                    code = str(error.get("code") or "")
                else:
                    msg, code = str(error), ""
                suffix = f" [{code}]" if code else ""
                raise IOError(f"GPTMe stream failed:{suffix} {msg}")

            choices = data.get("choices")
            if isinstance(choices, list) and choices and isinstance(choices[0], dict):
                choice = choices[0]
                if choice.get("finish_reason") == "error":
                    raise IOError("GPTMe stream failed: finish_reason error (model busy)")
                delta = choice.get("delta")
                if isinstance(delta, dict):
                    piece = delta.get("content")
                    if isinstance(piece, str) and piece:
                        yield ("content", piece)
            usage = data.get("usage")
            if isinstance(usage, dict) and usage:
                yield ("usage", usage)

    def _usage_dict(
        self, usage: Optional[Dict[str, Any]], prompt_text: str, completion_text: str
    ) -> Dict[str, int]:
        if usage:
            prompt_tokens = int(usage.get("prompt_tokens") or count_tokens(prompt_text))
            completion_tokens = int(usage.get("completion_tokens") or count_tokens(completion_text))
            total = int(usage.get("total_tokens") or prompt_tokens + completion_tokens)
            return {
                "prompt_tokens": prompt_tokens,
                "completion_tokens": completion_tokens,
                "total_tokens": total,
            }
        prompt_tokens = count_tokens(prompt_text)
        completion_tokens = count_tokens(completion_text)
        return {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }

    def _create_stream(
        self,
        resp: Any,
        request_id: str,
        created_time: int,
        model: str,
    ) -> Generator[ChatCompletionChunk, None, None]:
        full_text = ""
        usage: Optional[Dict[str, Any]] = None
        try:
            for kind, value in self._parse_sse(resp):
                if kind == "content":
                    piece = cast(str, value)
                    full_text += piece
                    yield ChatCompletionChunk(
                        id=request_id,
                        choices=[
                            Choice(
                                index=0,
                                delta=ChoiceDelta(content=piece, role="assistant"),
                                finish_reason=None,
                            )
                        ],
                        created=created_time,
                        model=model,
                    )
                elif kind == "usage":
                    usage = cast(Dict[str, Any], value)
        except IOError:
            raise
        except Exception as e:
            raise IOError(f"GPTMe stream failed: {e}") from e

        final_chunk = ChatCompletionChunk(
            id=request_id,
            choices=[
                Choice(
                    index=0,
                    delta=ChoiceDelta(content=None),
                    finish_reason="stop",
                )
            ],
            created=created_time,
            model=model,
        )
        final_chunk.usage = self._usage_dict(usage, "", full_text)
        yield final_chunk

    def _create_non_stream(
        self,
        resp: Any,
        request_id: str,
        created_time: int,
        model: str,
        ctx: List[Dict[str, Any]],
    ) -> ChatCompletion:
        full_text = ""
        usage: Optional[Dict[str, Any]] = None
        try:
            for kind, value in self._parse_sse(resp):
                if kind == "content":
                    full_text += cast(str, value)
                elif kind == "usage":
                    usage = cast(Dict[str, Any], value)
        except IOError:
            raise
        except Exception as e:
            raise IOError(f"GPTMe request failed: {e}") from e

        prompt_text = "\n".join(_content_to_text(m.get("content")) for m in ctx)
        usage_dict = self._usage_dict(usage, prompt_text, full_text)
        return ChatCompletion(
            id=request_id,
            choices=[
                Choice(
                    index=0,
                    message=ChatCompletionMessage(role="assistant", content=full_text),
                    finish_reason="stop",
                )
            ],
            created=created_time,
            model=model,
            usage=CompletionUsage(
                prompt_tokens=usage_dict["prompt_tokens"],
                completion_tokens=usage_dict["completion_tokens"],
                total_tokens=usage_dict["total_tokens"],
            ),
        )


class Chat(BaseChat):
    def __init__(self, client: "GPTMe"):
        self.completions = Completions(client)


class GPTMe(OpenAICompatibleProvider):
    """GPT.me chat provider (https://gpt.me/chat) — no API key required.

    Usage:
        from llm4free.llm import GPTMe

        client = GPTMe()
        response = client.chat.completions.create(
            model="gpt-6-luna",  # or "gpt-6-1-terra" (Think)
            messages=[{"role": "user", "content": "Hello!"}],
        )
        print(response.choices[0].message.content)

    Free allowance is enforced by the upstream (5 messages/day per IP,
    check with ``client.get_credits()``); exhausted allowance raises IOError.
    """

    url = BASE_URL
    api_endpoint = API_ENDPOINT
    working = True
    required_auth = False
    supports_stream = True
    supports_message_history = True
    supports_system_message = True
    default_model = DEFAULT_MODEL
    AVAILABLE_MODELS = AVAILABLE_MODELS

    def __init__(
        self,
        api_key: Optional[str] = None,
        timeout: int = DEFAULT_TIMEOUT,
        proxies: Optional[Dict[str, str]] = None,
        **kwargs: Any,
    ):
        tools = kwargs.pop("tools", None)
        super().__init__(tools=tools, proxies=proxies)
        self.api_key = api_key  # unused: upstream needs no key
        self.timeout = timeout
        self.credits: Optional[int] = None
        self.bonus: Optional[str] = None
        self.chat = Chat(self)

    def _store_credits(self, credits: Any, bonus: Any = None) -> None:
        try:
            n = int(credits)
        except (TypeError, ValueError):
            return
        self.credits = n
        if isinstance(bonus, str):
            self.bonus = bonus

    def get_credits(self) -> Optional[int]:
        """GET /api/chat?credits=1 — remaining free messages (spends nothing)."""
        try:
            resp = self.session.get(
                f"{API_ENDPOINT}?credits=1",
                headers={
                    "Accept": "application/json",
                    "Referer": f"{BASE_URL}/chat",
                    "User-Agent": _USER_AGENT,
                },
                timeout=self.timeout,
            )
            if resp.status_code != 200:
                return self.credits
            data = resp.json()
        except Exception:
            return self.credits
        if isinstance(data, dict):
            self._store_credits(data.get("credits"), data.get("bonus"))
        return self.credits

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        return list(AVAILABLE_MODELS)


if __name__ == "__main__":
    from rich import print

    client = GPTMe()
    print(f"Available models: {client.models.list()}")
    print(f"Free messages left today: {client.get_credits()}")
    response = client.chat.completions.create(
        model="gpt-6-luna",
        messages=[{"role": "user", "content": "Say hello in exactly 3 words."}],
        stream=False,
    )
    if response.choices[0].message and response.choices[0].message.content:
        print(response.choices[0].message.content)
