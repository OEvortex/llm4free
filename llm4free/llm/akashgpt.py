import threading
import json
import time
import threading
import uuid
from typing import Any, Dict, Generator, List, Literal, Optional, Union, overload

from llm4free.browser_requests.cdp import CDPSession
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

AVAILABLE_MODELS = [
    "openai-gpt-oss-120b",
    "Meta-Llama-3-3-70B-Instruct",
]


async def wait_for_page(session: CDPSession, js_condition: str, timeout: float = 30.0) -> bool:
    """Wait for a page-side condition using a single evaluate_js call.

    The browser waits (requestAnimationFrame loop), not the client — no
    ``asyncio.sleep()`` on the Python side. Returns True when the condition
    becomes true, False on timeout.
    """
    deadline_ms = int(timeout * 1000)
    js = (
        "(() => {"
        "return new Promise(resolve => {"
        "const start = Date.now();"
        "const check = () => {"
        "try { if (" + js_condition + ") resolve(true); } catch {}"
        "if (Date.now() - start > " + str(deadline_ms) + ") resolve(false);"
        "else requestAnimationFrame(check);"
        "};"
        "check();"
        "});"
        "})()"
    )
    try:
        return await session.evaluate_js(js)
    except Exception:
        return False


# Persistent browser session (reused across turns).
_akash_session = None
_akash_session_lock = threading.Lock()
_akash_initialized = False


async def _ensure_session() -> CDPSession:
    """Return a live persistent CDP session, creating one if needed."""
    global _akash_session, _akash_initialized
    if _akash_session is not None and _akash_initialized:
        try:
            await _akash_session.get_title()
            return _akash_session
        except Exception:
            try:
                await _akash_session.close()
            except Exception:
                pass
            _akash_session = None
            _akash_initialized = False

    with _akash_session_lock:
        if _akash_session is not None and _akash_initialized:
            try:
                await _akash_session.get_title()
                return _akash_session
            except Exception:
                try:
                    await _akash_session.close()
                except Exception:
                    pass
                _akash_session = None
                _akash_initialized = False

        session = CDPSession(headless=True)
        await session.start()
        await session.navigate("https://chat.akash.network/")
        await session.install_console_capture()
        await session.evaluate_js("window.__llm4free_console = [];")
        _akash_session = session
        _akash_initialized = True
        return session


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
        if model not in AVAILABLE_MODELS:
            model = AVAILABLE_MODELS[0]
        request_id = f"chatcmpl-{uuid.uuid4()}"
        created_time = int(time.time())
        if stream:
            return self._stream(request_id, created_time, model, messages, timeout)
        return self._non_stream(request_id, created_time, model, messages, timeout)

    def _stream(self, request_id, created_time, model, messages, timeout):
        import asyncio
        import threading

        result = []

        def _run():
            loop = asyncio.new_event_loop()
            asyncio.set_event_loop(loop)
            try:
                async def run():
                    session = await _ensure_session()
                    try:
                        # Reset the per-request console buffer so we only read
                        # chunks produced by this request.
                        await session.evaluate_js("window.__llm4free_console = [];")
                        payload = {
                            "id": uuid.uuid4().hex,
                            "messages": messages,
                            "model": model,
                            "temperature": 0.6,
                            "topP": 0.9,
                            "context": [],
                        }
                        js = """
                        (async () => {
                          try {
                            const res = await fetch('https://chat.akash.network/api/chat', {
                              method: 'POST',
                              headers: {'content-type': 'application/json'},
                              body: JSON.stringify(%s)
                            });
                            if(!res.ok) { console.log('AKASH_ERR:' + res.status); return; }
                            const reader = res.body.getReader();
                            const decoder = new TextDecoder();
                            let buf = '';
                            while(true) {
                              const {done, value} = await reader.read();
                              if(done) break;
                              buf += decoder.decode(value);
                              const lines = buf.split('\\n');
                              buf = lines.pop() || '';
                              for(const line of lines) {
                                if(!line.trim()) continue;
                                if(line.startsWith('0:')) {
                                  try {
                                    let c = line.slice(2);
                                    if(c.startsWith('"') && c.endsWith('"')) c = JSON.parse(c);
                                    console.log('AKASH_CHUNK:' + c);
                                  } catch(e) {}
                                }
                              }
                            }
                            console.log('AKASH_DONE');
                          } catch(e) { console.log('AKASH_ERR:' + e.toString()); }
                        })();
                        """ % json.dumps(payload)
                        await session.evaluate_js(js)
                        start = time.time()
                        seen = 0
                        while time.time() - start < (timeout or 90):
                            try:
                                buf = await session.evaluate_js("(window.__llm4free_console||[]).slice().join('\\n')")
                            except Exception:
                                break
                            if not isinstance(buf, str):
                                await wait_for_page(
                                    session,
                                    "document.readyState === 'complete'",
                                    timeout=0.5,
                                )
                                continue
                            lines = buf.split("\n")
                            for line in lines[seen:]:
                                seen += 1
                                if not line:
                                    continue
                                if line.startswith("AKASH_ERR:"):
                                    raise IOError(f"AkashGPT request failed: {line}")
                                if line.startswith("AKASH_DONE"):
                                    break
                                if line.startswith("AKASH_CHUNK:"):
                                    content = line[len("AKASH_CHUNK:") :]
                                    result.append(ChatCompletionChunk(
                                        id=request_id,
                                        choices=[Choice(index=0, delta=ChoiceDelta(content=content, role="assistant"), finish_reason=None)],
                                        created=created_time,
                                        model=model,
                                    ))
                            if any(l.startswith("AKASH_DONE") or l.startswith("AKASH_ERR") for l in lines[seen-10:seen]):
                                break
                            # Page-side wait for new console output instead of fixed sleep.
                            await wait_for_page(
                                session,
                                "(window.__llm4free_console||[]).join('\\n').split('\\n').length > "
                                + str(len(lines)),
                                timeout=0.5,
                            )
                        result.append(ChatCompletionChunk(
                            id=request_id,
                            choices=[Choice(index=0, delta=ChoiceDelta(content=None, role=None), finish_reason="stop")],
                            created=created_time,
                            model=model,
                        ))
                    except Exception as exc:
                        result.append(IOError(f"AkashGPT request failed: {exc}"))
                        # Reset the persistent session on error so the next turn gets a fresh browser.
                        global _akash_session, _akash_initialized
                        if _akash_session:
                            try:
                                await _akash_session.close()
                            except Exception:
                                pass
                            _akash_session = None
                            _akash_initialized = False
                loop.run_until_complete(run())
            finally:
                loop.close()

        t = threading.Thread(target=_run, daemon=True)
        t.start()
        t.join(timeout or 90)
        # Surface any error captured during the run.
        for item in result:
            if isinstance(item, IOError):
                raise item
        return iter(result)

    def _non_stream(self, request_id, created_time, model, messages, timeout):
        chunks = list(self._stream(request_id, created_time, model, messages, timeout))
        content = ""
        for c in chunks:
            if c.choices and c.choices[0].delta and c.choices[0].delta.content:
                content += c.choices[0].delta.content
        prompt_tokens = count_tokens(format_prompt(messages))
        completion_tokens = count_tokens(content)
        return ChatCompletion(
            id=request_id,
            choices=[Choice(index=0, message=ChatCompletionMessage(role="assistant", content=content), finish_reason="stop")],
            created=created_time,
            model=model,
            usage=CompletionUsage(prompt_tokens=prompt_tokens, completion_tokens=completion_tokens, total_tokens=prompt_tokens + completion_tokens),
        )


class Chat(BaseChat):
    def __init__(self, client: "AkashGPT"):
        self.completions = Completions(client)


class AkashGPT(OpenAICompatibleProvider):
    required_auth = False
    AVAILABLE_MODELS = AVAILABLE_MODELS
    default_model = AVAILABLE_MODELS[0]

    def __init__(self, **kwargs):
        super().__init__(**kwargs)
        self.chat = Chat(self)

    @classmethod
    def get_models(cls, api_key=None):
        return cls.AVAILABLE_MODELS

    @property
    def models(self):
        return SimpleModelList(type(self).AVAILABLE_MODELS)

if __name__ == "__main__":
    from rich import print
    from llm4free.AIutel import timeIt

    @timeIt
    def main():
        akash = AkashGPT()
        messages = [
            {"role": "system", "content": "You are a helpful assistant."},
            {"role": "user", "content": "Hello, how are you?"},
        ]
        completion = akash.chat.completions.create(model="openai-gpt-oss-120b", messages=messages, stream=True)
        for chunk in completion:
            print(chunk.choices[0].delta.content or "", end="", flush=True)

    main()
