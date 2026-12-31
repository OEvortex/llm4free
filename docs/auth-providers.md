# API-Key Providers (`llm4free.llm.Auth`)

Providers that need an API key are described in a single catalog file,
`llm4free/llm/Auth/provider.yaml`, instead of one module each. At import time
`llm4free.llm.Auth.unified` turns every entry into an
`OpenAICompatibleProvider` subclass, so adding or fixing a provider is a YAML
edit — no Python required.

```python
from llm4free.llm.Auth import unified, catalog

unified.slugs()  # ['nvidia', 'huggingface', 'openrouter', ...]
unified.get_provider_class("nvidia")  # <class 'llm4free.llm.Auth.unified.Nvidia'>

client = unified.create_provider("nvidia", api_key="nvapi-...")
response = client.chat.completions.create(
    model="meta/llama-3.3-70b-instruct",
    messages=[{"role": "user", "content": "Hello"}],
)
```

The same classes are registered with `llm4free.client.Client`, so
`Client(api_key="nvapi-...").chat.completions.create(model="...")` can route to
them like any hand-written provider.

## Catalog fields

| field | meaning |
|---|---|
| `slug` | unique identifier (lowercase, kebab-case) |
| `class_name` | class exposed to the provider registry (`Nvidia`) |
| `display_name` / `description` | human-readable metadata |
| `family` | wire format: `openai_compat` (or `anthropic`) |
| `base_url` | full chat-completions endpoint |
| `models_url` | model-catalog endpoint used when `fetch_models` is true |
| `api_key_env` | environment variable holding the key |
| `requires_auth` / `api_key_optional` | whether a key is mandatory / still optional |
| `timeout` | default request timeout in seconds |
| `known_models` | fallback list used when a model fetch fails |
| `supports_tools` / `supports_vision` / `supports_thinking` | capability flags |
| `headers` | extra static request headers |
| `fetch_models` | fetch the model list from `models_url` |
| `models_impersonate` | curl_cffi profile for the model fetch |
| `implemented_by` | module that still hand-implements this provider |
| `transport` | per-provider quirks for the shared completions base |
| `model_parser` | field mapping for the provider's `/models` payload |

### `transport`

`transport` maps onto `llm4free.llm.base.OpenAICompatCompletions` attributes, so
two providers with the same wire format but a different handshake stay honest:

| key | effect |
|---|---|
| `error_label` | name used in raised `IOError` messages |
| `impersonate` | curl_cffi profile for chat POSTs (`null` to omit) |
| `stream_via_module` | stream through the module-level compat client |
| `proxies_on_session` | push proxies into the session instead of per request |
| `count_prompt_tokens` / `count_delta_tokens` | local token accounting |
| `delta_content_keys` | keys checked for streamed text (`[content, reasoning_content]`) |
| `non_stream_delta_fallback` | accept `delta` payloads in non-stream mode |
| `non_stream_tool_calls` | propagate `tool_calls` in non-stream responses |
| `non_stream_echo_ids` | echo request id/created time over payload ids |
| `non_stream_print_errors` / `catch_curl_errors` | error reporting details |
| `format_tools_payload` | normalise `tools` with `format_tool_calls` |
| `default_max_tokens` / `default_top_p` | sampling defaults |
| `stream_error_suffix` / `non_stream_error_suffix` | error message suffixes |
| `send_headers` | send the session headers with the POST |
| `status_check` | `raise` (`raise_for_status`) or `ioerror` (status-code check) |
| `status_error_template` | message for `ioerror`, with `{label}` `{status}` `{reason}` `{text}` |
| `max_tokens_mode` | `default` (always send), `only_if_set`, `always` |
| `default_temperature` / `default_top_p` | sampling defaults, `null` to omit |
| `stream_field` | include `"stream"` in the payload |
| `stream_extra` | extra payload keys merged only for streaming calls |
| `extra_payload` | extra payload keys merged into every call |
| `stream_final_chunk` | append the synthetic `finish_reason="stop"` chunk |
| `stream_chunk_usage` | attach token usage to streamed chunks |
| `usage_mode` | `server` (trust reported usage) or `estimate` (count locally) |
| `delta_role_passthrough` / `delta_role_default` | streamed delta role handling |
| `stream_finish_reason_passthrough` | copy the provider's `finish_reason` in stream chunks |
| `non_stream_raw_tool_calls` | pass raw `tool_calls` through without validation |
| `tools_mode` | `raw`, `format` (via `format_tool_calls`) or `none` |
| `accepts_stop` / `accepts_online_search` / `accepts_tool_choice` | optional request params |
| `convert_model_name` | run the model id through `convert_model_name` |
| `request_id_prefix` | prefix for generated completion ids (`""` for uuid-only) |
| `endpoint_attr` | client attribute holding the URL (`base_url` or `api_endpoint`) |
| `proxies_fallback_to_client` | fall back to `client.proxies` when proxies are unset |

### `model_parser`

| key | default | meaning |
|---|---|---|
| `array_path` | `data` | JSON key holding the model array |
| `id_field` | `id` | model id field |
| `name_field` | `name` | display name field |
| `context_field` | `context_length` | context window field |
| `output_field` | `max_completion_tokens` | max output token field |
| `flatten_field` | – | unwrap each entry under this key first |
| `cooldown_minutes` | `60` | cache TTL for fetched models |

## Adding a provider

1. Append an entry to `llm4free/llm/Auth/provider.yaml`.
2. That's it — `unified` builds the class, and
   `llm4free.client`'s package scan registers it automatically.

Test it without touching the packaged file by dropping a YAML file into
`$LLM4FREE_PROVIDERS_DIR` (default `~/.llm4free/providers`), or at runtime:

```python
from llm4free.llm.Auth import catalog

catalog.register_custom_provider(
    {
        "slug": "my-gateway",
        "class_name": "MyGateway",
        "display_name": "My Gateway",
        "family": "openai_compat",
        "base_url": "https://gateway.example/v1/chat/completions",
        "models_url": "https://gateway.example/v1/models",
        "api_key_env": "MY_GATEWAY_API_KEY",
        "known_models": ["my-model"],
        "fetch_models": True,
    }
)
```

Runtime registrations win over YAML entries with the same slug and survive
`catalog.reload()`.

## Discovering configured providers

```python
from llm4free.llm.Auth import catalog

catalog.configured_providers()  # entries whose API key is in the environment
catalog.detect_provider_from_env()  # honours $LLM4FREE_PROVIDER, else first key found
catalog.describe(catalog.get("openrouter"))
```

## Models and caches

`GET {models_url}` is parsed through the entry's `model_parser` and cached in
`~/.llm4free/models/<slug>.json` (override with `$LLM4FREE_MODELS_CACHE`).
Context and output limits are whatever the provider reports — nothing is
inferred locally. Fetch failures never raise — the entry falls back to
`known_models`.

```python
from llm4free.llm.Auth import model_fetcher

model_fetcher.refresh_provider_models("nvidia")  # force a re-fetch
model_fetcher.model_ids(catalog.get("nvidia"))  # cached / fetched / fallback ids
model_fetcher.get_fetched_models(catalog.get("nvidia"))  # ids + reported limits
```

## Hooks

Request headers, payloads and errors can be observed without forking a provider:

```python
from llm4free.llm.Auth import hooks


@hooks.register_headers_listener
def add_trace(provider, headers):
    return {"X-Trace-Id": "abc123"}


@hooks.register_request_listener
def add_seed(provider, payload):
    return {**payload, "seed": 7}


@hooks.register_error_listener
def on_error(provider, error):
    print(provider.slug, error)  # returning True asks for a retry
```

Listeners are per-process, never raise into the request path, and are cleared
with `hooks.reset_listeners()`.

## Provider status

Twelve of the thirteen key-based providers are generated from the catalog
(`nvidia`, `huggingface`, `openrouter`, `cerebras`, `sambanova`, `groq`,
`upstage`, `zenmux`, `together`, `two-ai`, `textpollinations`,
`uncensoredchat`). Only `deep_ai` still has a module: it posts a form-encoded,
non-OpenAI payload (`chatHistory`, `chat_style`, …) and reads a plain-text
response, which the JSON/SSE transport cannot express.

## Migrating a hand-written provider

A module stays in `llm4free/llm/Auth/` only while it needs a transport the shared
base cannot express. To migrate one:

1. Add its entry to `provider.yaml` and delete the `implemented_by` line.
2. Replace the module body with a re-export shim:

   ```python
   from llm4free.llm.Auth.unified import Groq

   __all__ = ["Groq"]
   ```

3. Verify the streamed and non-streamed payloads still match, then delete the
   module once the historical import path no longer matters.
