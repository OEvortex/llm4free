"""Catalog-driven API-key providers.

Every catalog entry without ``implemented_by`` becomes a fully functional
``OpenAICompatibleProvider`` subclass here at import time, so adding a provider
is a ``provider.yaml`` edit instead of a new module:

    from llm4free.llm.Auth import unified

    unified.slugs()                    # ['nvidia', 'huggingface', ...]
    unified.get_provider_class('nvidia')   # <class '...unified.Nvidia'>
    client = unified.create_provider('nvidia', api_key='nvapi-...')
    client.chat.completions.create(model=..., messages=[...])

The generated classes are bound into this module's namespace (``unified.Nvidia``
and friends) so ``llm4free.client``'s package scan discovers them exactly like
hand-written providers.
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from typing import Any, Dict, List, Optional, Tuple, Type, Union, cast

from llm4free.browser_requests._http.compat import Session
from llm4free.litagent import LitAgent
from llm4free.llm.base import (
    BaseChat,
    OpenAICompatCompletions,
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
    ToolCall,
    count_tokens,
)

from . import catalog, hooks, model_fetcher
from .catalog import ProviderInfo

logger = logging.getLogger(__name__)


class CatalogCompletions(OpenAICompatCompletions):
    """``chat.completions`` for a catalog entry.

    Payload shape, transport details and chunk assembly come from the entry's
    ``transport`` block, so providers that differ only in wire details stay
    declarative; request hooks see the outgoing payload and error listeners
    see failures.
    """

    info: ProviderInfo

    @property
    def config(self) -> catalog.TransportConfig:
        """The transport configuration this provider was generated from."""
        return self.info.transport

    def _hooked(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        return hooks.apply_request_hooks(self.info, dict(payload))

    # -- payload -----------------------------------------------------------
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
        proxies: Optional[Dict[str, str]] = None,
        tools: Optional[List[Any]] = None,
        tool_choice: Optional[Union[str, Dict[str, Any]]] = None,
        stop: Optional[Union[str, List[str]]] = None,
        online_search: Optional[bool] = None,
        **kwargs: Any,
    ) -> Any:
        """Create a chat completion, streaming or not."""
        cfg = self.config
        client = self._client

        if cfg.convert_model_name and hasattr(client, "convert_model_name"):
            model = client.convert_model_name(model)

        payload: Dict[str, Any] = {"model": model, "messages": messages}
        if cfg.stream_field:
            payload["stream"] = stream

        if cfg.max_tokens_mode == "only_if_set":
            if max_tokens is not None:
                payload["max_tokens"] = max_tokens
        else:
            payload["max_tokens"] = cfg.default_max_tokens if max_tokens is None else max_tokens

        temperature = cfg.default_temperature if temperature is None else temperature
        if temperature is not None:
            payload["temperature"] = temperature
        top_p = cfg.default_top_p if top_p is None else top_p
        if top_p is not None:
            payload["top_p"] = top_p

        if tools:
            if cfg.tools_mode == "format":
                payload["tools"] = self.format_tool_calls(tools)
            elif cfg.tools_mode == "raw":
                payload["tools"] = tools
        if tool_choice and cfg.accepts_tool_choice:
            payload["tool_choice"] = tool_choice
        if stop is not None and cfg.accepts_stop:
            payload["stop"] = stop
        if online_search is not None and cfg.accepts_online_search:
            payload["extra_body"] = {"online_search": online_search}

        payload.update(cfg.extra_payload)
        payload.update(kwargs)

        request_id = f"{cfg.request_id_prefix}{uuid.uuid4()}"
        created_time = int(time.time())

        if stream:
            payload.update(cfg.stream_extra)
            return self._create_stream(request_id, created_time, model, payload, timeout, proxies)
        return self._create_non_stream(request_id, created_time, model, payload, timeout, proxies)

    # -- transport ---------------------------------------------------------
    def _post(
        self,
        payload: Dict[str, Any],
        *,
        stream: bool,
        timeout: Optional[int],
        proxies: Optional[Dict[str, str]],
    ) -> Any:
        cfg = self.config
        client = self._client

        if cfg.proxies_on_session and proxies is not None:
            client.session.proxies.update(cast(Any, proxies))
        elif cfg.proxies_on_session:
            client.session.proxies.update(cast(Any, {}))

        url = getattr(client, cfg.endpoint_attr, None) or client.base_url
        post_kwargs: Dict[str, Any] = {
            "json": payload,
            "stream": stream,
            "timeout": timeout or client.timeout,
        }
        if cfg.send_headers:
            post_kwargs["headers"] = client.headers
        if not cfg.proxies_on_session:
            post_kwargs["proxies"] = proxies
            if call_proxies := (
                proxies
                or (getattr(client, "proxies", None) if cfg.proxies_fallback_to_client else None)
            ):
                post_kwargs["proxies"] = call_proxies
        if self.post_impersonate:
            post_kwargs["impersonate"] = self.post_impersonate
        return client.session.post(url, **post_kwargs)

    def _check_status(self, response: Any) -> None:
        cfg = self.config
        if cfg.status_check != "ioerror":
            response.raise_for_status()
            return
        status = getattr(response, "status_code", 200)
        if status != 200:
            template = cfg.status_error_template or (
                "{label} request failed with status code {status}: {text}"
            )
            raise IOError(
                template.format(
                    label=cfg.error_label,
                    status=status,
                    reason=getattr(response, "reason", ""),
                    text=getattr(response, "text", ""),
                )
            )

    # -- streaming ---------------------------------------------------------
    def _create_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        timeout: Optional[int] = None,
        proxies: Optional[Dict[str, str]] = None,
    ):
        cfg = self.config
        payload = self._hooked(payload)
        try:
            response = self._post(payload, stream=True, timeout=timeout, proxies=proxies)
            self._check_status(response)

            estimate_usage = cfg.usage_mode == "estimate"
            prompt_tokens = (
                count_tokens([msg.get("content", "") for msg in payload.get("messages", [])])
                if (cfg.count_prompt_tokens or estimate_usage)
                else 0
            )
            completion_tokens = 0
            total_tokens = prompt_tokens if estimate_usage else 0

            for line in response.iter_lines(decode_unicode=True):
                if not line:
                    continue
                line = line.strip() if isinstance(line, str) else line
                if not isinstance(line, str) or not line.startswith("data:"):
                    continue
                data_str = line[5:].strip()
                if data_str == "[DONE]":
                    break
                try:
                    data = json.loads(data_str)
                    choices = data.get("choices")
                    if not choices and choices is not None:
                        continue
                    choice_data = choices[0] if choices else {}
                    delta_data = choice_data.get("delta", {})
                    finish_reason = (
                        choice_data.get("finish_reason")
                        if cfg.stream_finish_reason_passthrough
                        else None
                    )

                    usage_data = data.get("usage", {})
                    if usage_data and not estimate_usage:
                        prompt_tokens = usage_data.get("prompt_tokens", prompt_tokens)
                        completion_tokens = usage_data.get("completion_tokens", completion_tokens)
                        total_tokens = usage_data.get("total_tokens", total_tokens)

                    content = self._delta_text(delta_data)
                    if content:
                        completion_tokens += count_tokens(content) if cfg.count_delta_tokens else 1
                        total_tokens = prompt_tokens + completion_tokens

                    chunk = ChatCompletionChunk(
                        id=request_id,
                        choices=[
                            Choice(
                                index=choice_data.get("index", 0),
                                delta=ChoiceDelta(
                                    content=content,
                                    role=(
                                        (
                                            delta_data.get("role")
                                            if cfg.delta_role_passthrough
                                            else None
                                        )
                                        or (
                                            "assistant"
                                            if cfg.delta_role_default and content
                                            else None
                                        )
                                    ),
                                    tool_calls=delta_data.get("tool_calls"),
                                ),
                                finish_reason=finish_reason,
                                logprobs=choice_data.get("logprobs"),
                            )
                        ],
                        created=created_time,
                        model=model,
                        system_fingerprint=data.get("system_fingerprint"),
                    )
                    if cfg.stream_chunk_usage:
                        chunk.usage = {
                            "prompt_tokens": prompt_tokens,
                            "completion_tokens": completion_tokens,
                            "total_tokens": total_tokens,
                            "estimated_cost": None,
                        }
                    yield chunk
                except json.JSONDecodeError:
                    continue

            if cfg.stream_final_chunk:
                chunk = ChatCompletionChunk(
                    id=request_id,
                    choices=[
                        Choice(
                            index=0,
                            delta=ChoiceDelta(content=None, role=None, tool_calls=None),
                            finish_reason="stop",
                            logprobs=None,
                        )
                    ],
                    created=created_time,
                    model=model,
                    system_fingerprint=None,
                )
                if cfg.stream_chunk_usage:
                    chunk.usage = {
                        "prompt_tokens": prompt_tokens,
                        "completion_tokens": completion_tokens,
                        "total_tokens": total_tokens,
                        "estimated_cost": None,
                    }
                yield chunk

        except Exception as exc:  # noqa: BLE001 - re-raised as a provider IOError
            hooks.notify_error(self.info, exc)
            self._raise_io_error(self.stream_error_suffix, exc)

    # -- non-streaming -----------------------------------------------------
    def _create_non_stream(
        self,
        request_id: str,
        created_time: int,
        model: str,
        payload: Dict[str, Any],
        timeout: Optional[int] = None,
        proxies: Optional[Dict[str, str]] = None,
    ) -> ChatCompletion:
        cfg = self.config
        try:
            response = self._post(
                self._hooked(payload), stream=False, timeout=timeout, proxies=proxies
            )
            self._check_status(response)
            data = response.json()

            choices = []
            for choice_d in data.get("choices", []):
                message_d = choice_d.get("message") or {"role": "assistant", "content": ""}
                raw_tool_calls = message_d.get("tool_calls")
                if raw_tool_calls and cfg.non_stream_raw_tool_calls:
                    tool_calls: Any = raw_tool_calls
                elif raw_tool_calls and cfg.non_stream_tool_calls:
                    tool_calls = [ToolCall.model_validate(call) for call in raw_tool_calls]
                else:
                    tool_calls = None
                choices.append(
                    Choice(
                        index=choice_d.get("index", 0),
                        message=ChatCompletionMessage(
                            role=message_d.get("role", "assistant"),
                            content=message_d.get("content", ""),
                            tool_calls=tool_calls,
                        ),
                        finish_reason=choice_d.get("finish_reason", "stop"),
                    )
                )

            usage_data = data.get("usage", {})
            if cfg.usage_mode == "estimate":
                prompt_est = count_tokens(
                    [m.get("content", "") for m in payload.get("messages", [])]
                )
                completion_est = count_tokens(
                    "".join(str(c.message.content or "") for c in choices if c.message is not None)
                )
                usage = CompletionUsage(
                    prompt_tokens=prompt_est,
                    completion_tokens=completion_est,
                    total_tokens=prompt_est + completion_est,
                )
            else:
                usage = CompletionUsage(
                    prompt_tokens=usage_data.get("prompt_tokens", 0),
                    completion_tokens=usage_data.get("completion_tokens", 0),
                    total_tokens=usage_data.get("total_tokens", 0),
                )
            return ChatCompletion(
                id=request_id if cfg.non_stream_echo_ids else data.get("id", request_id),
                choices=choices,
                created=(
                    created_time if cfg.non_stream_echo_ids else data.get("created", created_time)
                ),
                model=data.get("model", model),
                usage=usage,
            )
        except Exception as exc:  # noqa: BLE001 - reported, then re-raised
            hooks.notify_error(self.info, exc)
            self._raise_io_error(self.non_stream_error_suffix, exc)


def _build_chat_class(info: ProviderInfo) -> Any:
    class Chat(BaseChat):
        """``client.chat`` for one catalog provider."""

        def __init__(self, client: Any) -> None:
            self.completions = client.completions

    Chat.__name__ = f"{info.class_name}Chat"
    Chat.__qualname__ = Chat.__name__
    return Chat


def _fingerprint_headers(api_key: Optional[str], browser: str) -> Dict[str, str]:
    headers = {
        "Accept": "application/json",
        "Content-Type": "application/json",
        "User-Agent": "",
    }
    try:
        agent = LitAgent()
        fingerprint = agent.generate_fingerprint(browser)
        headers["Accept-Language"] = fingerprint.get("accept_language", "en-US,en;q=0.9")
        headers["User-Agent"] = fingerprint.get("user_agent", agent.random())
    except Exception:  # noqa: BLE001 - fingerprinting is best-effort
        logger.debug("user-agent fingerprint failed", exc_info=True)
        headers["Accept-Language"] = "en-US,en;q=0.9"
        try:
            headers["User-Agent"] = LitAgent().random()
        except Exception:  # noqa: BLE001
            headers["User-Agent"] = ""
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    return headers


def _build_completions_class(info: ProviderInfo) -> Type[CatalogCompletions]:
    attrs: Dict[str, Any] = dict(info.transport.as_class_attrs())
    attrs["info"] = info
    attrs["__doc__"] = f"OpenAI-compatible completions for {info.display_name}."
    completions_cls = type(f"{info.class_name}Completions", (CatalogCompletions,), attrs)
    return completions_cls


def build_provider_class(info: ProviderInfo) -> Type[OpenAICompatibleProvider]:
    """Create the provider class for one catalog entry.

    Args:
        info: Catalog entry describing the provider.

    Returns:
        An ``OpenAICompatibleProvider`` subclass named ``info.class_name`` with
        the same constructor shape as the hand-written providers:
        ``(api_key=None, browser="chrome", timeout=<entry timeout>, proxies=None)``.
    """
    completions_cls = _build_completions_class(info)
    chat_cls: Any = _build_chat_class(info)

    class CatalogAuthProvider(OpenAICompatibleProvider):
        """Provider generated from ``provider.yaml``."""

        required_auth = info.requires_auth
        supports_tools = info.supports_tools
        supports_tool_choice = info.supports_tools
        AVAILABLE_MODELS: List[str] = list(info.known_models)
        provider_slug = info.slug
        provider_info = info

        @classmethod
        def get_models(cls, api_key: Optional[str] = None) -> List[str]:
            """Return model ids, fetching and caching them when possible."""
            key = api_key or info.api_key_from_env()
            try:
                models = model_fetcher.model_ids(info, key)
            except Exception:  # noqa: BLE001 - listing must not raise
                logger.debug("model listing failed for %s", info.slug, exc_info=True)
                models = []
            return models or list(cls.AVAILABLE_MODELS)

        @classmethod
        def update_available_models(cls, api_key: Optional[str] = None) -> None:
            """Refresh ``AVAILABLE_MODELS`` from the provider (best effort)."""
            models = cls.get_models(api_key)
            if models:
                cls.AVAILABLE_MODELS = models

        def __init__(
            self,
            api_key: Optional[str] = None,
            browser: str = "chrome",
            timeout: Optional[int] = None,
            proxies: Optional[dict] = None,
        ) -> None:
            api_key = api_key or info.api_key_from_env()
            if info.requires_auth and not api_key:
                raise ValueError(f"API key is required for {info.display_name}")

            self.api_key = api_key
            self.timeout = timeout or info.timeout
            self.proxies = proxies or {}
            self.base_url = info.base_url
            if info.transport.endpoint_attr != "base_url":
                setattr(self, info.transport.endpoint_attr, info.base_url)
            self.session = Session()
            self.headers = hooks.apply_headers(info, _fingerprint_headers(api_key, browser))
            self.session.headers.update(self.headers)
            if self.proxies:
                try:
                    self.session.proxies.update(self.proxies)
                except Exception:  # noqa: BLE001
                    logger.debug("could not apply proxies to %s", info.slug, exc_info=True)

            self.completions = completions_cls(self)
            self.chat = chat_cls(self)

            if not info.requires_auth or api_key:
                self._start_background_model_fetch(api_key)

        @property
        def models(self) -> SimpleModelList:
            return SimpleModelList(type(self).AVAILABLE_MODELS)

        def __repr__(self) -> str:
            key = "set" if self.api_key else "unset"
            return f"<{type(self).__name__} slug={info.slug!r} api_key={key}>"

    CatalogAuthProvider.__name__ = info.class_name
    CatalogAuthProvider.__qualname__ = info.class_name
    CatalogAuthProvider.__module__ = __name__
    CatalogAuthProvider.__doc__ = (
        f"{info.display_name}: {info.description}\n\nGenerated from "
        f"``llm4free/llm/Auth/provider.yaml`` (slug ``{info.slug}``)."
    )
    return CatalogAuthProvider


_class_cache: Dict[str, Type[OpenAICompatibleProvider]] = {}


def get_provider_class(slug: str) -> Type[OpenAICompatibleProvider]:
    """Return (building on first use) the provider class for ``slug``."""
    key = slug.strip().lower()
    if key in _class_cache:
        return _class_cache[key]
    info = catalog.get(key)
    if info is None:
        raise KeyError(f"unknown provider slug: {slug}")
    if not info.is_generated:
        raise ValueError(
            f"provider {slug!r} is implemented by "
            f"llm4free.llm.Auth.{info.implemented_by}; no generated class exists"
        )
    cls = build_provider_class(info)
    _class_cache[key] = cls
    globals()[cls.__name__] = cls
    return cls


def completions_class_for(slug: str) -> Type[CatalogCompletions]:
    """Return the ``chat.completions`` class for ``slug`` without building the provider."""
    info = catalog.get(slug)
    if info is None:
        raise KeyError(f"unknown provider slug: {slug}")
    return _build_completions_class(info)


def provider_classes() -> Dict[str, Type[OpenAICompatibleProvider]]:
    """Every generated provider, keyed by class name."""
    return {
        info.class_name: get_provider_class(info.slug) for info in catalog.generated_providers()
    }


def slugs() -> List[str]:
    """Slugs of the generated providers, in catalog order."""
    return [info.slug for info in catalog.generated_providers()]


def create_provider(slug: str, api_key: Optional[str] = None, **kwargs: Any) -> Any:
    """Instantiate a catalog provider by slug.

    Args:
        slug: Provider slug from ``provider.yaml``.
        api_key: API key; defaults to the entry's environment variable.
        **kwargs: Passed to the provider constructor.

    Returns:
        The provider instance.
    """
    return get_provider_class(slug)(api_key=api_key, **kwargs)


def register(info: ProviderInfo) -> Type[OpenAICompatibleProvider]:
    """Expose a provider built from a runtime-registered catalog entry."""
    _class_cache.pop(info.slug, None)
    return get_provider_class(info.slug)


def catalog_summary() -> List[Dict[str, Any]]:
    """Every catalog entry as a JSON-friendly dict (generated and hand-written)."""
    return [catalog.describe(info) for info in catalog.list_providers()]


def _materialize() -> Tuple[List[str], List[str]]:
    """Bind a class per generated entry into this module's namespace."""
    generated: List[str] = []
    failed: List[str] = []
    for info in catalog.generated_providers():
        try:
            cls = get_provider_class(info.slug)
            globals()[cls.__name__] = cls
            generated.append(cls.__name__)
        except Exception:  # noqa: BLE001 - one bad entry must not break the package
            logger.warning("could not build provider %s", info.slug, exc_info=True)
            failed.append(info.slug)
    return generated, failed


GENERATED_CLASS_NAMES, FAILED_SLUGS = _materialize()

__all__ = [
    "CatalogCompletions",
    "build_provider_class",
    "catalog_summary",
    "completions_class_for",
    "create_provider",
    "get_provider_class",
    "provider_classes",
    "register",
    "slugs",
    *GENERATED_CLASS_NAMES,
]
