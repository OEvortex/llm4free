"""Base class for Brave search implementations."""

from __future__ import annotations

from time import sleep
from typing import Any, cast

from llm4free.browser_requests._http.compat import Session

from llm4free.litagent import LitAgent


class BraveBase:
    """Base class for Brave search engines."""

    def __init__(
        self,
        timeout: int = 10,
        proxies: dict[str, str] | None = None,
        verify: bool = True,
        lang: str = "en-US",
        sleep_interval: float = 0.0,
        impersonate: str = "safari15_5",
    ):
        """Initialize Brave base client.

        Args:
            timeout: Timeout value for requests.
            proxies: Dictionary of proxy settings.
            verify: SSL verification flag.
            lang: Language setting.
            sleep_interval: Sleep interval between requests.
            impersonate: Browser to impersonate (deprecated, kept for compatibility).
        """
        self.timeout = timeout
        self.proxies = proxies
        self.verify = verify
        self.lang = lang
        self.sleep_interval = sleep_interval
        self.base_url = "https://search.brave.com"

        self.session = Session(
            proxies=cast(Any, proxies),
            verify=verify,
            timeout=timeout,
            impersonate=cast(Any, impersonate),
        )
        self.session.headers.update(LitAgent().generate_fingerprint())

    def _fetch_page(self, params: dict[str, str]) -> str:
        """Fetch an HTML results page from ``self.search_url`` with retries.

        Args:
            params: Query parameters for the request.

        Returns:
            HTML content of the response.

        Raises:
            Exception: If the request fails.
        """
        headers = dict(self.session.headers) if getattr(self, "session", None) else {}
        headers.update(
            {
                "Referer": "https://search.brave.com/",
                "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9",
            }
        )

        attempts = 3
        backoff = 1.0
        last_exc: Exception | None = None

        for _ in range(attempts):
            try:
                resp = self.session.get(
                    self.search_url,
                    params=params,
                    headers=headers,
                    timeout=self.timeout,
                )
                resp.raise_for_status()
                return resp.text
            except Exception as exc:
                last_exc = exc
                try:
                    code = getattr(exc, "code", None) or getattr(exc, "status_code", None)
                except Exception:
                    code = None
                if code in (429, 500, 502, 503, 504):
                    sleep(backoff)
                    backoff *= 2
                    continue
                raise Exception(f"Failed to GET {self.search_url}: {exc}") from exc

        raise Exception(f"Failed to GET {self.search_url} after retries: {last_exc}") from last_exc
