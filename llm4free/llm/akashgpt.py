"""AkashChat (https://chat.akash.network) guest provider.

Reverse-engineered from live traffic:

* ``GET /api/auth/session/`` establishes an anonymous server-side session and
  must be called once before chatting (without it ``/api/chat`` answers
  ``403 {"success":false,"message":"Unauthorized: Invalid session"}``);
* ``POST /api/chat`` takes UI-style messages::

      {"id": "<uuid>", "model": "openai-gpt-oss-120b", "context": [],
       "messages": [{"id": "m1", "role": "user",
                     "parts": [{"type": "text", "text": "hi"}]}]}

  OpenAI-style ``{"role", "content"}`` messages are rejected with
  ``400 No valid messages provided``;
* the reply is an SSE stream of AI-SDK events
  (``data: {"type":"text-delta","delta":"OK"}``) terminated by ``data: [DONE]``.

Everything runs over plain HTTP; no browser is required.
"""

import json
import re
import time
import uuid
from typing import Any, Dict, Generator, List, Optional

from llm4free.browser_requests._http.compat import Session
from llm4free.litagent import LitAgent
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
    format_prompt,
)

BASE_URL = "https://chat.akash.network"
SESSION_ENDPOINT = f"{BASE_URL}/api/auth/session/"
CHAT_ENDPOINT = f"{BASE_URL}/api/chat"
MODELS_ENDPOINT = f"{BASE_URL}/api/models/"

AVAILABLE_MODELS = [
    "openai-gpt-oss-120b",
    "Meta-Llama-3-3-70B-Instruct",
]
DEFAULT_MODEL = AVAILABLE_MODELS[0]


def _to_ui_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Convert OpenAI-style messages to the UI-message parts format the API expects."""
    system_parts: List[str] = []
    ui_messages: List[Dict[str, Any]] = []
    for msg in messages:
        role = msg.get("role", "user")
        content = msg.get("content", "")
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
    return ui_messages


def _iter_deltas(response: Any) -> Generator[str, None, None]:
    """Yield text deltas from the AI-SDK SSE stream."""
    for raw_line in response.iter_lines():
        if not raw_line:
            continue
        line = raw_line.decode("utf-8", "replace") if isinstance(raw_line, bytes) else raw_line
        line = line.strip()
        if not line:
            continue
        if line.startswith("data:"):
            line = line[5:].strip()
        if not line or line == "[DONE]":
            continue
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        event_type = event.get("type", "")
        if event_type == "error" or event.get("error"):
            raise IOError(
                f"AkashGPT stream error: {event.get('errorText') or event.get('error') or event}"
            )
        if event_type in ("text-delta", "text") and isinstance(event.get("delta"), str):
            yield event["delta"]


class Completions(BaseCompletions):
    def __init__(self, client: "AkashGPT"):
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
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        **kwargs: Any,
    ) -> Any:
        resolved = model if model in AVAILABLE_MODELS else DEFAULT_MODEL
        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())
        payload = {
            "id": uuid.uuid4().hex,
            "messages": _to_ui_messages(messages),
            "model": resolved,
            "context": [],
        }
        if stream:
            return self._create_stream(
                request_id, created_time, resolved, payload, messages, timeout, proxies
            )
        return self._create_non_stream(
            request_id, created_time, resolved, payload, messages, timeout, proxies
        )

    def _post(self, payload: Dict[str, Any], timeout: Optional[int], proxies: Optional[dict]):
        return self._client.request(
            CHAT_ENDPOINT,
            payload,
            timeout=timeout,
            proxies=proxies,
            stream=True,
            headers={"Accept": "text/event-stream"},
        )

    def _create_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        messages: List[Dict[str, Any]],
        timeout: Optional[int],
        proxies: Optional[dict],
    ) -> Generator[ChatCompletionChunk, None, None]:
        prompt_tokens = count_tokens(format_prompt(messages))
        completion_tokens = 0
        try:
            response = self._post(payload, timeout, proxies)
            for delta_text in _iter_deltas(response):
                completion_tokens = (
                    count_tokens(delta_text) if not completion_tokens else completion_tokens
                )
                chunk = ChatCompletionChunk(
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
                chunk.usage = {
                    "prompt_tokens": prompt_tokens,
                    "completion_tokens": completion_tokens,
                    "total_tokens": prompt_tokens + completion_tokens,
                }
                yield chunk
        except Exception as exc:
            raise IOError(f"AkashGPT request failed: {exc}") from exc

        final = ChatCompletionChunk(
            id=request_id,
            choices=[Choice(index=0, delta=ChoiceDelta(content=None), finish_reason="stop")],
            created=created_time,
            model=model,
        )
        final.usage = {
            "prompt_tokens": prompt_tokens,
            "completion_tokens": completion_tokens,
            "total_tokens": prompt_tokens + completion_tokens,
        }
        yield final

    def _create_non_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        messages: List[Dict[str, Any]],
        timeout: Optional[int],
        proxies: Optional[dict],
    ) -> ChatCompletion:
        try:
            response = self._post(payload, timeout, proxies)
            content = "".join(_iter_deltas(response))
        except Exception as exc:
            raise IOError(f"AkashGPT request failed: {exc}") from exc

        prompt_tokens = count_tokens(format_prompt(messages))
        completion_tokens = count_tokens(content)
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
            usage=CompletionUsage(
                prompt_tokens=prompt_tokens,
                completion_tokens=completion_tokens,
                total_tokens=prompt_tokens + completion_tokens,
            ),
        )


class Chat(BaseChat):
    def __init__(self, client: "AkashGPT"):
        self.completions = Completions(client)


class AkashGPT(OpenAICompatibleProvider):
    """AkashChat guest client (anonymous session, no API key)."""

    required_auth = False
    # chat.akash.network now sits behind a Cloudflare challenge that answers
    # every path (including /api/auth/session/) with a 403 interstitial.
    working = False
    AVAILABLE_MODELS = AVAILABLE_MODELS
    default_model = DEFAULT_MODEL
    timeout = 120

    def __init__(self, timeout: int = 120, proxies: Optional[Dict[str, str]] = None, **kwargs: Any):
        super().__init__(proxies=proxies)
        self.timeout = timeout
        self.session = Session()
        self.session.headers.update(
            {
                "accept": "*/*",
                "accept-language": "en-US,en;q=0.9",
                "origin": BASE_URL,
                "referer": f"{BASE_URL}/",
                "user-agent": LitAgent().random(),
            }
        )
        if proxies:
            self.session.proxies.update(proxies)
        self._session_ready = False
        self._session_token: Optional[str] = None
        self.chat = Chat(self)

    def _bootstrap(self, timeout: Optional[int] = None) -> None:
        """Mint the anonymous session token that ``/api/chat`` requires.

        The token arrives as an HttpOnly, ``Partitioned`` cookie that the HTTP
        client's cookie jar drops, so it is captured from ``Set-Cookie`` and
        replayed explicitly on every chat request.
        """
        response = self.session.get(
            SESSION_ENDPOINT,
            timeout=timeout or self.timeout,
            impersonate="chrome120",
        )
        match = re.search(r"session_token=([^;,\s]+)", response.headers.get("set-cookie", ""))
        self._session_token = match.group(1) if match else None
        self._session_ready = True

    def request(
        self,
        url: str,
        payload: Dict[str, Any],
        *,
        timeout: Optional[int] = None,
        proxies: Optional[dict] = None,
        stream: bool = False,
        headers: Optional[Dict[str, str]] = None,
    ) -> Any:
        """POST JSON to ``url``, bootstrapping the guest session first."""
        if not self._session_ready:
            self._bootstrap(timeout)
        kwargs: Dict[str, Any] = {
            "json": payload,
            "timeout": timeout or self.timeout,
            "stream": stream,
            "impersonate": "chrome120",
        }
        merged = dict(self.session.headers)
        if self._session_token:
            merged["cookie"] = f"session_token={self._session_token}"
        if headers:
            merged.update(headers)
        kwargs["headers"] = merged
        if proxies:
            kwargs["proxies"] = proxies
        response = self.session.post(url, **kwargs)

        if response.status_code == 403:
            # The anonymous session expired; mint a fresh token and retry once.
            if stream:
                response.close()
            self._bootstrap(timeout)
            if self._session_token:
                kwargs["headers"] = {
                    **kwargs["headers"],
                    "cookie": f"session_token={self._session_token}",
                }
            response = self.session.post(url, **kwargs)

        if response.status_code != 200:
            body = response.text if not stream else ""
            if stream:
                body = response.read().decode("utf-8", "replace")
            raise IOError(f"AkashGPT failed ({response.status_code}): {body[:300]}")
        return response

    @classmethod
    def get_models(cls, api_key: Optional[str] = None) -> List[str]:
        return cls.AVAILABLE_MODELS

    @property
    def models(self) -> SimpleModelList:
        return SimpleModelList(type(self).AVAILABLE_MODELS)


if __name__ == "__main__":
    from rich import print

    akash = AkashGPT()
    completion = akash.chat.completions.create(
        model="openai-gpt-oss-120b",
        messages=[{"role": "user", "content": "Hello, how are you?"}],
        stream=True,
    )
    for chunk in completion:
        print(chunk.choices[0].delta.content or "", end="", flush=True)
