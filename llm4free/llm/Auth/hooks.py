"""Extension points around catalog-generated providers.

Three kinds of listener can be registered by user code (or tests) without
editing the catalog:

* **headers** -- add or override request headers (proxy metadata, tracing ids).
* **request** -- inspect/mutate the JSON payload before it is sent.
* **error** -- observe failures and optionally request a retry.

Listeners are called with the provider's :class:`~llm4free.llm.Auth.catalog.ProviderInfo`
and must never raise; exceptions are logged and ignored so a broken listener
cannot take down a request.
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Dict, List, Optional

from .catalog import ProviderInfo

logger = logging.getLogger(__name__)

HeadersListener = Callable[[ProviderInfo, Dict[str, str]], Optional[Dict[str, str]]]
RequestListener = Callable[[ProviderInfo, Dict[str, Any]], Optional[Dict[str, Any]]]
ErrorListener = Callable[[ProviderInfo, BaseException], Optional[bool]]


class ProviderRetryableError(RuntimeError):
    """Raised by listeners to ask the caller to retry the request."""


_headers_listeners: List[HeadersListener] = []
_request_listeners: List[RequestListener] = []
_error_listeners: List[ErrorListener] = []


def register_headers_listener(fn: HeadersListener) -> HeadersListener:
    """Register a headers listener (usable as a decorator)."""
    _headers_listeners.append(fn)
    return fn


def register_request_listener(fn: RequestListener) -> RequestListener:
    """Register a payload listener (usable as a decorator)."""
    _request_listeners.append(fn)
    return fn


def register_error_listener(fn: ErrorListener) -> ErrorListener:
    """Register an error listener (usable as a decorator)."""
    _error_listeners.append(fn)
    return fn


def reset_listeners() -> None:
    """Drop every registered listener (mainly for tests)."""
    _headers_listeners.clear()
    _request_listeners.clear()
    _error_listeners.clear()


def apply_headers(info: ProviderInfo, headers: Dict[str, str]) -> Dict[str, str]:
    """Merge the catalog's static headers and every headers listener into ``headers``."""
    merged: Dict[str, str] = dict(headers)
    merged.update(info.headers)
    for listener in list(_headers_listeners):
        try:
            extra = listener(info, dict(merged))
        except Exception:  # noqa: BLE001 - listeners must not break requests
            logger.warning("headers listener %r failed", listener, exc_info=True)
            continue
        if extra:
            merged.update({str(k): str(v) for k, v in extra.items()})
    return merged


def apply_request_hooks(info: ProviderInfo, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Run every request listener over ``payload`` and return the result."""
    current = payload
    for listener in list(_request_listeners):
        try:
            updated = listener(info, current)
        except Exception:  # noqa: BLE001
            logger.warning("request listener %r failed", listener, exc_info=True)
            continue
        if isinstance(updated, dict):
            current = updated
    return current


def notify_error(info: ProviderInfo, error: BaseException) -> bool:
    """Tell listeners about ``error``.

    Returns:
        ``True`` when any listener asked for a retry.
    """
    retry = False
    for listener in list(_error_listeners):
        try:
            if listener(info, error):
                retry = True
        except Exception:  # noqa: BLE001
            logger.warning("error listener %r failed", listener, exc_info=True)
    return retry


def listener_count() -> Dict[str, int]:
    """Number of registered listeners per kind (diagnostics)."""
    return {
        "headers": len(_headers_listeners),
        "request": len(_request_listeners),
        "error": len(_error_listeners),
    }
