"""best-driver backend — Rust (PyO3 + Tokio) CDP engine for Python.

`best-driver <https://pypi.org/project/best-driver/>`_ is a native Rust
``cdylib`` that launches Chrome directly and multiplexes every tab over a
single flattened CDP WebSocket (``Target.attachToTarget`` with
``flatten: true``) — so there is no Node driver, no chromedriver process and
no per-command subprocess spawn like the ``agent-browser`` CLI backend.

It matches the API surface :class:`...cdp.CDPSession` already exposes:

* ``tab.evaluate(expression)`` — JS eval that awaits promises and returns
  JSON-deserialized values (runs in a stealth isolated world, no
  ``Runtime.enable``);
* ``tab.send(method, params)`` — arbitrary raw CDP command on the tab's
  flattened session (xlsx the escape hatch);
* ``tab.get(url)`` / ``tab.title()`` / ``tab.url()`` / ``tab.content()``;
* ``tab.get_cookies()`` / ``tab.set_cookies(cookies)``;
* ``tab.listen_console()`` — opt-in, refcounted ``Runtime.enable`` stream;
* ``tab.is_alive()`` — live renderer health check.

Problems with the Rust engine are surfaced as :class:`~.base` errors
through the usual ``CDPSession`` facade.
"""

from __future__ import annotations

import asyncio
import random
from typing import Any, List, Optional

from litprinter import ic

from .base import BaseBackend

try:  # pragma: no cover - import guard; dependency installed via ``uv add``
    import best_driver as _best_driver
except Exception as exc:  # pragma: no cover
    _best_driver = None
    _BEST_DRIVER_IMPORT_ERROR = exc


class BestDriverBackend(BaseBackend):
    """Rust ``best-driver`` engine placed on the common CDP backend face.

    The engine owns its own browser process + flattened CDP WebSocket, so
    every method is just a thin async wrapper.
    """

    engine = "best-driver"

    def __init__(
        self,
        session_id: str,
        host: str = "127.0.0.1",
        port: Optional[int] = None,
        user_data_dir: Optional[str] = None,
        headless: bool = True,
        launch_stealth_chrome: bool = False,
        proxy: Optional[str] = None,
        **_: Any,
    ) -> None:
        self.session_id = session_id
        self.host = host
        self.port = port
        self.user_data_dir = user_data_dir
        self.headless = headless
        self.launch_stealth_chrome = launch_stealth_chrome
        self._proxy = proxy
        self._browser: Any = None
        self._tab: Any = None
        self.console_buffer: List[str] = []
        self.network_requests: List[dict] = []
        self.network_responses: List[dict] = []
        self._console_stream: Any = None
        self._console_task: Optional[asyncio.Task] = None
        self._req_task: Optional[asyncio.Task] = None
        self._resp_task: Optional[asyncio.Task] = None
        self._event_queues: dict = {}
        self._current_url = ""
        self._started = False

    # ------------------------------------------------------------------ #
    # Lifecycle
    # ------------------------------------------------------------------ #
    async def start(self) -> None:
        """Launch Chrome through best-driver and attach to its main tab."""
        if self._started:
            return
        if _best_driver is None:  # pragma: no cover - dependency guard
            raise RuntimeError(
                "best-driver is not installed; run 'uv add best-driver' "
                f"({_BEST_DRIVER_IMPORT_ERROR})"
            )
        kwargs: dict = {"headless": self.headless}
        if self.user_data_dir:
            kwargs["user_data_dir"] = self.user_data_dir
        if self._proxy:
            kwargs["proxy"] = self._proxy
        self._browser = await _best_driver.start(**kwargs)
        self._tab = await self._browser.main_tab()
        self._started = True

    async def _ensure(self) -> Any:
        if not self._started:
            await self.start()
        return self._tab

    # ------------------------------------------------------------------ #
    # Navigation & evaluation
    # ------------------------------------------------------------------ #
    async def navigate(self, url: str, force: bool = False) -> None:
        tab = await self._ensure()
        neutral = url.rstrip("/").split("?")[0]
        current = self._current_url.rstrip("/").split("?")[0]
        if current == neutral and not force:
            return
        try:
            await tab.get(url, wait_until="load")
        except Exception as exc:  # noqa: BLE001
            ic(f"best-driver navigate failed: {exc}")
            raise
        self._current_url = url

    async def evaluate_js(self, expression: str) -> Any:
        tab = await self._ensure()
        try:
            return await tab.evaluate(expression)
        except Exception as exc:  # noqa: BLE001
            ic(f"evaluate_js failed: {exc}")
            return None

    async def evaluate_js_stdin(self, expression: str) -> Any:
        """best-driver takes arbitrarily large JS — same as ``evaluate_js``."""
        return await self.evaluate_js(expression)

    # ------------------------------------------------------------------ #
    # Data
    # ------------------------------------------------------------------ #
    async def get_user_agent(self) -> str:
        return (await self.evaluate_js("navigator.userAgent")) or ""

    async def get_cookies_list(self, urls: Optional[List[str]] = None) -> List[dict]:
        tab = await self._ensure()
        try:
            cookies = await tab.get_cookies(urls or None)
            return [dict(c) for c in cookies]
        except Exception as exc:  # noqa: BLE001
            ic(f"get_cookies_list failed: {exc}")
            return []

    async def set_cookies(self, cookies: List[dict]) -> None:
        if not cookies:
            return
        tab = await self._ensure()
        try:
            await tab.set_cookies(cookies)
        except Exception as exc:  # noqa: BLE001
            ic(f"set_cookies failed: {exc}")

    async def get_title(self) -> str:
        tab = await self._ensure()
        try:
            return await tab.title()
        except Exception as exc:  # noqa: BLE001
            ic(f"get_title failed: {exc}")
            return ""

    # ------------------------------------------------------------------ #
    # Interaction
    # ------------------------------------------------------------------ #
    async def click(self, x: int = 200, y: int = 400) -> None:
        tab = await self._ensure()
        try:
            await tab.mouse_click(x, y)
        except Exception as exc:  # noqa: BLE001
            ic(f"click failed: {exc}")
            try:
                await tab.evaluate(
                    f"(document.elementFromPoint({x},{y})||{{}}).click?.()"
                )
            except Exception:  # noqa: BLE001
                pass

    async def click_selector(self, selector: str) -> None:
        tab = await self._ensure()
        import json as _json

        quoted = _json.dumps(selector)
        try:
            await tab.evaluate(
                f"var els=document.querySelectorAll({quoted});"
                f"var el=els && els[0];"
                f"if (el && el.click) el.click(); (!!el) + ''"
            )
        except Exception as exc:  # noqa: BLE001
            ic(f"click_selector failed: {exc}")

    async def mouse_move(self, x: int, y: int) -> None:
        tab = await self._ensure()
        try:
            await tab.mouse_move(x, y)
        except Exception as exc:  # noqa: BLE001
            ic(f"mouse_move failed: {exc}")

    async def scroll(self, direction: str = "down", amount: int = 300) -> None:
        tab = await self._ensure()
        try:
            if direction == "down":
                await tab.scroll_down(float(amount))
            else:
                await tab.scroll_up(float(amount))
        except Exception as exc:  # noqa: BLE001
            ic(f"scroll failed: {exc}")

    async def bypass_turnstile(self) -> None:
        await self.click(random.randint(150, 350), random.randint(300, 500))
        await self.mouse_move(random.randint(100, 400), random.randint(200, 500))
        await asyncio.sleep(0.2)

    # ------------------------------------------------------------------ #
    # Console streaming
    # ------------------------------------------------------------------ #
    async def install_console_capture(self) -> None:
        self.console_buffer.clear()
        await self.evaluate_js(
            "window.__llm4free_console = window.__llm4free_console || [];"
            "window.console.log = (function(orig){"
            "  return function(){"
            "    window.__llm4free_console.push(Array.prototype.join.call(arguments,' '));"
            "    orig.apply(console, arguments);"
            "  };"
            "})(window.console.log);"
        )

    async def poll_console(
        self, marker: str, timeout: float = 30.0, interval: float = 0.5
    ) -> Optional[str]:
        deadline = asyncio.get_event_loop().time() + timeout
        consumed = 0
        while asyncio.get_event_loop().time() < deadline:
            for line in self.console_buffer[consumed:]:
                consumed += 1
                if marker in line:
                    return line
            try:
                line = await self.evaluate_js(_marker_scan_js(marker))
                for candidate in str(line or "").split("\n"):
                    if marker in candidate:
                        return candidate
            except Exception:  # noqa: BLE001
                pass
            await asyncio.sleep(interval)
        return None

    # ------------------------------------------------------------------ #
    # Events
    # ------------------------------------------------------------------ #
    async def wait_for_event(self, method: str, timeout: float = 30.0) -> dict:
        """Wait for one event; best-driver exposes no raw event feed, so
        this degrades to an empty event (same shape as a timeout)."""
        await asyncio.sleep(min(timeout, 0.05))
        return {}

    def add_event_handler(self, method: str, destination: Any) -> None:
        self._event_queues[method] = destination

    def remove_event_handler(self, method: str, destination: Any) -> None:
        self._event_queues.pop(method, None)

    # ------------------------------------------------------------------ #
    # Shutdown
    # ------------------------------------------------------------------ #
    async def close(self) -> None:
        for task in (self._console_task, self._req_task, self._resp_task):
            if task is not None:
                task.cancel()
        if self._tab is not None:
            try:
                await self._tab.close()
            except Exception:  # noqa: BLE001
                pass
        if self._browser is not None:
            try:
                await self._browser.stop()
            except Exception:  # noqa: BLE001
                pass
        self._tab = None
        self._browser = None
        self._started = False


def _marker_scan_js(marker: str) -> str:
    """JS that scans the in-page console buffer for ``marker``."""
    import json as _json

    quoted = _json.dumps(marker)
    return (
        "(window.__llm4free_console||[]).join('\\n').split('\\n')"
        f".find(l => l.indexOf({quoted}) !== -1) || null"
    )


__all__ = ["BestDriverBackend"]
