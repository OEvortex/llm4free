"""Provider catalog for llm4free API-key providers.

The catalog lives in ``provider.yaml`` next to this module. Reading it through
:func:`list_providers` / :func:`get` means a new API-key provider only needs a
YAML entry -- :mod:`llm4free.llm.Auth.unified` builds the provider class.

Additional providers can be layered on without touching the packaged file:

* Drop a YAML file into ``$LLM4FREE_PROVIDERS_DIR`` (default
  ``~/.llm4free/providers``). Each file holds a ``providers:`` list using the
  same schema, and is loaded before the first lookup.
* Or call :func:`register_custom_provider` at runtime, which takes precedence
  over both files.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

import yaml

logger = logging.getLogger(__name__)

CATALOG_FILENAME = "provider.yaml"
PROVIDER_DIR_ENV = "LLM4FREE_PROVIDERS_DIR"
DEFAULT_PROVIDER_DIR = Path.home() / ".llm4free" / "providers"
DEFAULT_PROVIDER_SLUG = "nvidia"


@dataclass(frozen=True)
class ModelParserConfig:
    """How to read a provider's ``/models`` payload."""

    array_path: str = "data"
    id_field: str = "id"
    name_field: str = "name"
    context_field: str = "context_length"
    output_field: str = "max_completion_tokens"
    flatten_field: Optional[str] = None
    cooldown_minutes: int = 60


@dataclass(frozen=True)
class TransportConfig:
    """Transport quirks applied to :class:`~llm4free.llm.base.OpenAICompatCompletions`."""

    error_label: str = "provider"
    impersonate: Optional[str] = "chrome120"
    stream_via_module: bool = False
    proxies_on_session: bool = False
    count_prompt_tokens: bool = True
    count_delta_tokens: bool = True
    delta_content_keys: Tuple[str, ...] = ("content",)
    non_stream_delta_fallback: bool = False
    non_stream_tool_calls: bool = False
    non_stream_echo_ids: bool = False
    non_stream_print_errors: bool = False
    catch_curl_errors: bool = False
    format_tools_payload: bool = False
    default_max_tokens: Optional[int] = 2048
    default_temperature: Optional[float] = 0.7
    default_top_p: Optional[float] = 0.9
    status_error_template: Optional[str] = None
    accepts_tool_choice: bool = True
    stream_error_suffix: str = "stream request"
    non_stream_error_suffix: str = "non-stream request"
    # -- wire details (declared per provider in provider.yaml) --------------
    send_headers: bool = True
    encoding: str = "json"
    status_check: str = "raise"
    max_tokens_mode: str = "default"
    stream_field: bool = True
    stream_extra: Dict[str, Any] = field(default_factory=dict)
    extra_payload: Dict[str, Any] = field(default_factory=dict)
    stream_final_chunk: bool = True
    stream_chunk_usage: bool = True
    non_stream_raw_tool_calls: bool = False
    convert_model_name: bool = False
    request_id_prefix: str = "chatcmpl-"
    tools_mode: str = "raw"
    accepts_stop: bool = False
    accepts_online_search: bool = False
    proxies_fallback_to_client: bool = False
    endpoint_attr: str = "base_url"
    usage_mode: str = "server"          # "server" (trust payload usage) | "estimate"
    delta_role_default: bool = False     # default streamed delta role to "assistant"
    delta_role_passthrough: bool = True  # copy the provider's delta role through
    stream_finish_reason_passthrough: bool = True

    def as_class_attrs(self) -> Dict[str, Any]:
        """Return the attributes to set on a generated ``Completions`` class."""
        return {
            "error_label": self.error_label,
            "post_impersonate": self.impersonate,
            "stream_via_module": self.stream_via_module,
            "proxies_on_session": self.proxies_on_session,
            "count_prompt_tokens": self.count_prompt_tokens,
            "count_delta_tokens": self.count_delta_tokens,
            "delta_content_keys": tuple(self.delta_content_keys),
            "non_stream_delta_fallback": self.non_stream_delta_fallback,
            "non_stream_tool_calls": self.non_stream_tool_calls,
            "non_stream_echo_ids": self.non_stream_echo_ids,
            "non_stream_print_errors": self.non_stream_print_errors,
            "catch_curl_errors": self.catch_curl_errors,
            "format_tools_payload": self.format_tools_payload,
            "default_max_tokens": self.default_max_tokens,
            "default_temperature": self.default_temperature,
            "default_top_p": self.default_top_p,
            "stream_error_suffix": self.stream_error_suffix,
            "non_stream_error_suffix": self.non_stream_error_suffix,
        }


@dataclass(frozen=True)
class ProviderInfo:
    """One API-key provider, as described by its catalog entry."""

    slug: str
    class_name: str
    display_name: str
    description: str
    family: str
    base_url: str
    models_url: Optional[str] = None
    api_key_env: Optional[str] = None
    requires_auth: bool = True
    api_key_optional: bool = False
    timeout: int = 30
    known_models: Tuple[str, ...] = ()
    supports_tools: bool = False
    supports_vision: bool = False
    supports_thinking: bool = False
    headers: Dict[str, str] = field(default_factory=dict)
    fetch_models: bool = True
    models_impersonate: Optional[str] = None
    implemented_by: Optional[str] = None
    transport: TransportConfig = field(default_factory=TransportConfig)
    model_parser: ModelParserConfig = field(default_factory=ModelParserConfig)

    @property
    def is_generated(self) -> bool:
        """Whether :mod:`llm4free.llm.Auth.unified` builds this provider."""
        return not self.implemented_by

    def api_key_from_env(self) -> Optional[str]:
        """Return the API key from the environment, if configured."""
        if not self.api_key_env:
            return None
        return os.environ.get(self.api_key_env) or None

    def is_configured(self, api_key: Optional[str] = None) -> bool:
        """Whether this provider can be used right now."""
        return bool(self.api_key_optional or api_key or self.api_key_from_env())


def _parse_entry(entry: Dict[str, Any], *, source: str = CATALOG_FILENAME) -> ProviderInfo:
    """Build a :class:`ProviderInfo` from one raw catalog mapping."""
    if not isinstance(entry, dict) or not entry.get("slug"):
        raise ValueError(f"invalid provider entry in {source}: {entry!r}")

    slug = str(entry["slug"]).strip().lower()
    raw_parser = entry.get("model_parser") or {}
    raw_transport = entry.get("transport") or {}

    parser = ModelParserConfig(
        array_path=raw_parser.get("array_path", "data"),
        id_field=raw_parser.get("id_field", "id"),
        name_field=raw_parser.get("name_field", "name"),
        context_field=raw_parser.get("context_field", "context_length"),
        output_field=raw_parser.get("output_field", "max_completion_tokens"),
        flatten_field=raw_parser.get("flatten_field"),
        cooldown_minutes=int(raw_parser.get("cooldown_minutes", 60)),
    )
    default_transport = TransportConfig()
    transport = replace(
        default_transport,
        **{
            key: dict(value) if isinstance(value, dict) else value
            for key, value in raw_transport.items()
            if key in TransportConfig.__dataclass_fields__
        },
    )
    if "delta_content_keys" in raw_transport:
        transport = replace(
            transport, delta_content_keys=tuple(raw_transport["delta_content_keys"])
        )

    return ProviderInfo(
        slug=slug,
        class_name=str(entry.get("class_name") or _class_name_from_slug(slug)),
        display_name=str(entry.get("display_name") or slug),
        description=str(entry.get("description") or ""),
        family=str(entry.get("family") or "openai_compat"),
        base_url=str(entry.get("base_url") or ""),
        models_url=entry.get("models_url"),
        api_key_env=entry.get("api_key_env"),
        requires_auth=bool(entry.get("requires_auth", True)),
        api_key_optional=bool(entry.get("api_key_optional", False)),
        timeout=int(entry.get("timeout", 30)),
        known_models=tuple(entry.get("known_models") or ()),
        supports_tools=bool(entry.get("supports_tools", False)),
        supports_vision=bool(entry.get("supports_vision", False)),
        supports_thinking=bool(entry.get("supports_thinking", False)),
        headers=dict(entry.get("headers") or {}),
        fetch_models=bool(entry.get("fetch_models", True)),
        models_impersonate=entry.get("models_impersonate"),
        implemented_by=entry.get("implemented_by"),
        transport=transport,
        model_parser=parser,
    )


def _class_name_from_slug(slug: str) -> str:
    """``two-ai`` -> ``TwoAi`` so a slug can stand in for a class name."""
    return "".join(part.capitalize() for part in slug.replace("_", "-").split("-"))


def _packaged_catalog_path() -> Path:
    return Path(__file__).with_name(CATALOG_FILENAME)


def _read_yaml_file(path: Path) -> List[Dict[str, Any]]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("could not read provider catalog %s: %s", path, exc)
        return []
    if isinstance(data, dict):
        entries = data.get("providers") or []
    elif isinstance(data, list):
        entries = data
    else:
        return []
    return [e for e in entries if isinstance(e, dict)]


def _load_packaged_entries() -> List[Dict[str, Any]]:
    """Read the packaged ``provider.yaml`` (works from wheels and source trees)."""
    try:
        from importlib import resources

        text = (
            resources.files("llm4free.llm.Auth")
            .joinpath(CATALOG_FILENAME)
            .read_text(encoding="utf-8")
        )
        data = yaml.safe_load(text)
        if isinstance(data, dict) and "providers" in data:
            return [e for e in data["providers"] if isinstance(e, dict)]
    except Exception:  # noqa: BLE001 - fall back to the filesystem
        logger.debug("packaged provider catalog unavailable, reading from disk", exc_info=True)

    path = _packaged_catalog_path()
    if path.is_file():
        return _read_yaml_file(path)
    logger.warning("provider catalog not found at %s", path)
    return []


def provider_dirs() -> List[Path]:
    """Directories scanned for user-supplied provider catalogs, cheapest first."""
    dirs: List[Path] = []
    env = os.environ.get(PROVIDER_DIR_ENV)
    if env:
        dirs.extend(Path(part).expanduser() for part in env.split(os.pathsep) if part.strip())
    dirs.append(DEFAULT_PROVIDER_DIR)
    return dirs


_catalog_cache: Optional[Dict[str, ProviderInfo]] = None
_order_cache: Optional[List[str]] = None
_runtime_cache: Dict[str, ProviderInfo] = {}


def _load_file_entries() -> List[Dict[str, Any]]:
    entries = _load_packaged_entries()
    for directory in provider_dirs():
        if not directory.is_dir():
            continue
        for path in sorted(directory.glob("*.y*ml")):
            entries.extend(_read_yaml_file(path))
    return entries


def _build_catalog() -> Tuple[Dict[str, ProviderInfo], List[str]]:
    catalog: Dict[str, ProviderInfo] = {}
    order: List[str] = []
    for entry in _load_file_entries():
        try:
            info = _parse_entry(entry)
        except ValueError as exc:
            logger.warning("skipping provider entry: %s", exc)
            continue
        if info.slug not in catalog:
            order.append(info.slug)
        catalog[info.slug] = info
    for slug, info in _runtime_cache.items():
        if slug not in catalog:
            order.append(slug)
        catalog[slug] = info
    return catalog, order


def _load() -> Dict[str, ProviderInfo]:
    global _catalog_cache, _order_cache
    if _catalog_cache is None:
        _catalog_cache, _order_cache = _build_catalog()
    return _catalog_cache


def reload() -> int:
    """Drop every cache so the next lookup re-reads the YAML files.

    Returns:
        Number of providers in the reloaded catalog.
    """
    global _catalog_cache, _order_cache
    _catalog_cache = None
    _order_cache = None
    return len(_load())


def register_custom_provider(entry: Dict[str, Any]) -> ProviderInfo:
    """Register a provider from a mapping shaped like a catalog entry.

    Runtime registrations win over YAML entries with the same slug and survive
    :func:`reload`.

    Args:
        entry: Catalog entry mapping (must contain ``slug`` and ``base_url``).

    Returns:
        The parsed :class:`ProviderInfo`.
    """
    info = _parse_entry(entry, source="register_custom_provider")
    _runtime_cache[info.slug] = info
    reload()
    return info


def unregister_custom_provider(slug: str) -> bool:
    """Drop a runtime-registered provider.

    Returns:
        ``True`` when a registration was removed.
    """
    removed = _runtime_cache.pop(str(slug).strip().lower(), None) is not None
    if removed:
        reload()
    return removed


def get(slug: str) -> Optional[ProviderInfo]:
    """Return one provider by slug, or ``None``."""
    return _load().get(str(slug).strip().lower())


def slugs() -> List[str]:
    """Slugs in catalog order."""
    _load()
    return list(_order_cache or [])


def list_providers() -> List[ProviderInfo]:
    """Every catalog entry, in catalog order."""
    catalog = _load()
    return [catalog[slug] for slug in (_order_cache or []) if slug in catalog]


def generated_providers() -> List[ProviderInfo]:
    """Entries that :mod:`unified` turns into provider classes."""
    return [info for info in list_providers() if info.is_generated]


def detect_provider_from_env() -> ProviderInfo:
    """Pick the first configured provider, honouring ``LLM4FREE_PROVIDER``."""
    providers = list_providers()
    explicit = os.environ.get("LLM4FREE_PROVIDER", "").strip().lower()
    if explicit:
        match = _load().get(explicit)
        if match is not None:
            return match

    for info in providers:
        if info.api_key_from_env():
            return info

    for info in providers:
        if info.api_key_optional:
            return info

    return _load()[DEFAULT_PROVIDER_SLUG]


def configured_providers() -> List[ProviderInfo]:
    """Providers whose API key is present in the environment."""
    return [info for info in list_providers() if info.is_configured()]


def describe(info: ProviderInfo) -> Dict[str, Any]:
    """A JSON-friendly summary of a catalog entry."""
    return {
        "slug": info.slug,
        "class_name": info.class_name,
        "display_name": info.display_name,
        "description": info.description,
        "family": info.family,
        "base_url": info.base_url,
        "models_url": info.models_url,
        "api_key_env": info.api_key_env,
        "requires_auth": info.requires_auth,
        "configured": info.is_configured(),
        "generated": info.is_generated,
        "known_models": list(info.known_models),
        "supports": {
            "tools": info.supports_tools,
            "vision": info.supports_vision,
            "thinking": info.supports_thinking,
        },
        "headers": dict(info.headers),
        "timeout": info.timeout,
    }


def iter_models(info: ProviderInfo) -> Iterable[str]:
    """Iterate the fallback model ids declared for ``info``."""
    return iter(info.known_models)
