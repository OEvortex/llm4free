"""Model-list fetching and caching for API-key providers.

Each provider's ``/models`` endpoint is fetched through a JSON field mapping
declared in ``provider.yaml`` (see :class:`~llm4free.llm.Auth.catalog.ModelParserConfig`)
and cached on disk with a cooldown, so repeated ``list_models()`` calls do not
re-hit the network. Failures fall back to the entry's ``known_models`` and are
never raised to callers.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from llm4free.browser_requests._http.compat import Session

from .catalog import ModelParserConfig, ProviderInfo, get

logger = logging.getLogger(__name__)

CACHE_DIR_ENV = "LLM4FREE_MODELS_CACHE"
DEFAULT_CACHE_DIR = Path.home() / ".llm4free" / "models"
DEFAULT_COOLDOWN_MINUTES = 60


@dataclass
class FetchedModel:
    """One model reported by a provider's catalog endpoint."""

    id: str
    name: str = ""
    context_length: int = 0
    max_output_tokens: int = 0
    supports_images: bool = False
    supports_thinking: bool = False
    provider: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """JSON-friendly representation (used for the on-disk cache)."""
        return asdict(self)


def cache_dir() -> Path:
    """Directory holding the per-provider model caches."""
    env = os.environ.get(CACHE_DIR_ENV)
    return Path(env).expanduser() if env else DEFAULT_CACHE_DIR


def _cache_path(slug: str) -> Path:
    return cache_dir() / f"{slug}.json"


def _read_cache(slug: str, *, check_cooldown: bool = True) -> Optional[List[FetchedModel]]:
    path = _cache_path(slug)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

    if check_cooldown:
        fetched_at = float(data.get("fetched_at", 0) or 0)
        cooldown = float(data.get("cooldown_minutes", DEFAULT_COOLDOWN_MINUTES)) * 60
        if time.time() - fetched_at > cooldown:
            return None

    models: List[FetchedModel] = []
    for entry in data.get("models", []):
        if not isinstance(entry, dict) or not entry.get("id"):
            continue
        models.append(
            FetchedModel(
                id=str(entry["id"]),
                name=str(entry.get("name") or entry["id"]),
                context_length=int(entry.get("context_length") or 0),
                max_output_tokens=int(entry.get("max_output_tokens") or 0),
                supports_images=bool(entry.get("supports_images")),
                supports_thinking=bool(entry.get("supports_thinking")),
                provider=str(entry.get("provider") or slug),
                extra=entry.get("extra") or {},
            )
        )
    return models


def _write_cache(slug: str, models: Sequence[FetchedModel], cooldown_minutes: int) -> None:
    path = _cache_path(slug)
    payload = {
        "fetched_at": time.time(),
        "cooldown_minutes": cooldown_minutes,
        "models": [m.to_dict() for m in models],
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    except OSError as exc:
        logger.warning("could not cache models for %s: %s", slug, exc)


def clear_cache(slug: Optional[str] = None) -> None:
    """Delete the cached model list for ``slug`` (or all of them)."""
    if slug:
        try:
            _cache_path(slug).unlink()
        except OSError:
            pass
        return
    directory = cache_dir()
    if not directory.is_dir():
        return
    for path in directory.glob("*.json"):
        try:
            path.unlink()
        except OSError:
            pass


def raw_model_list(payload: Any, parser: ModelParserConfig | None = None) -> List[Dict[str, Any]]:
    """Pull the model array out of a ``/models`` payload."""
    array_path = parser.array_path if parser else "data"
    if isinstance(payload, list):
        return [m for m in payload if isinstance(m, dict)]
    if isinstance(payload, dict):
        for key in (array_path, "data", "models", "results"):
            value = payload.get(key)
            if isinstance(value, list):
                return [m for m in value if isinstance(m, dict)]
    return []


def parse_models(
    payload: Any, parser: ModelParserConfig, *, slug: str = ""
) -> List[FetchedModel]:
    """Map a provider payload onto :class:`FetchedModel` entries.

    Args:
        payload: Decoded JSON from the provider's models endpoint.
        parser: Field mapping from the provider's catalog entry.
        slug: Provider slug, stored on each model.

    Returns:
        Parsed models; entries without an id are skipped. Context and output
        limits are whatever the provider reports -- nothing is filled in.
    """
    models: List[FetchedModel] = []
    for raw in raw_model_list(payload, parser):
        entry = raw
        if parser.flatten_field and isinstance(entry.get(parser.flatten_field), dict):
            entry = entry[parser.flatten_field]

        model_id = entry.get(parser.id_field)
        if not model_id:
            continue
        model_id = str(model_id)

        context = _as_int(entry.get(parser.context_field))
        output = _as_int(entry.get(parser.output_field))
        images = _has_image_modality(entry)
        thinking = bool(
            entry.get("supports_reasoning") or entry.get("reasoning") or entry.get("thinking")
        )

        models.append(
            FetchedModel(
                id=model_id,
                name=str(entry.get(parser.name_field) or model_id),
                context_length=context,
                max_output_tokens=output,
                supports_images=images,
                supports_thinking=thinking,
                provider=slug,
            )
        )
    return models


def _as_int(value: Any) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return 0


def _has_image_modality(entry: Dict[str, Any]) -> bool:
    architecture = entry.get("architecture")
    if isinstance(architecture, dict):
        modalities = architecture.get("input_modalities")
        if isinstance(modalities, list) and "image" in modalities:
            return True
    modalities = entry.get("input_modalities")
    return isinstance(modalities, list) and "image" in modalities


def _auth_headers(info: ProviderInfo, api_key: Optional[str]) -> Dict[str, str]:
    headers = {"Accept": "application/json", **info.headers}
    key = api_key or info.api_key_from_env()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def fetch_models(info: ProviderInfo, api_key: Optional[str] = None) -> List[FetchedModel]:
    """Fetch and cache the model list for one provider.

    Args:
        info: Catalog entry to fetch for.
        api_key: Overrides the environment key for the request.

    Returns:
        Parsed models, or an empty list when the endpoint is unavailable.
    """
    if not info.fetch_models or not info.models_url:
        return []

    kwargs: Dict[str, Any] = {
        "headers": _auth_headers(info, api_key),
        "timeout": 10,
    }
    if info.models_impersonate:
        kwargs["impersonate"] = info.models_impersonate

    try:
        session = Session()
        response = session.get(info.models_url, **kwargs)
        if response.status_code >= 400:
            logger.debug("model fetch for %s returned %s", info.slug, response.status_code)
            return []
        payload = response.json()
    except Exception as exc:  # noqa: BLE001 - model listing must never raise
        logger.debug("model fetch for %s failed: %s", info.slug, exc)
        return []

    models = parse_models(payload, info.model_parser, slug=info.slug)
    if models:
        _write_cache(info.slug, models, info.model_parser.cooldown_minutes)
    return models


def get_fetched_models(
    info: ProviderInfo, api_key: Optional[str] = None, *, force_refresh: bool = False
) -> List[FetchedModel]:
    """Cached models when fresh, otherwise fetched, otherwise the entry's fallback."""
    if not force_refresh:
        cached = _read_cache(info.slug, check_cooldown=True)
        if cached:
            return cached

    fetched = fetch_models(info, api_key)
    if fetched:
        return fetched

    stale = _read_cache(info.slug, check_cooldown=False)
    if stale:
        return stale

    return [
        FetchedModel(id=model_id, name=model_id, provider=info.slug)
        for model_id in info.known_models
    ]


def model_ids(info: ProviderInfo, api_key: Optional[str] = None) -> List[str]:
    """Model ids for ``info``, cached or fetched, falling back to ``known_models``."""
    return [model.id for model in get_fetched_models(info, api_key)]


def refresh_provider_models(slug: str, api_key: Optional[str] = None) -> int:
    """Force-refresh one provider's model cache.

    Returns:
        Number of models now cached (0 when the provider cannot be fetched).
    """
    info = get(slug)
    if info is None:
        return 0
    clear_cache(info.slug)
    return len(fetch_models(info, api_key))


def refresh_all_provider_models(api_key: Optional[str] = None) -> Dict[str, int]:
    """Force-refresh every generated provider's model cache."""
    from .catalog import generated_providers

    return {
        info.slug: refresh_provider_models(info.slug, api_key)
        for info in generated_providers()
    }


def fetched_model_summary(info: ProviderInfo, api_key: Optional[str] = None) -> List[Dict[str, Any]]:
    """Model metadata as plain dicts, for documentation or CLI output."""
    return [model.to_dict() for model in get_fetched_models(info, api_key)]
