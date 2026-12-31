"""Base class for Yahoo search engines."""

from __future__ import annotations

from secrets import token_urlsafe
from typing import Any, Generic, TypeVar

from ...base import BaseSearchEngine

T = TypeVar("T")


class YahooSearchEngine(BaseSearchEngine[T], Generic[T]):
    """Base class for Yahoo search engines.

    Yahoo search is powered by Bing but has its own interface.
    All Yahoo searches use dynamic URLs with tokens for tracking.
    """

    provider = "yahoo"
    _base_url = "https://search.yahoo.com"

    def generate_ylt_token(self) -> str:
        """Generate Yahoo _ylt tracking token."""
        return token_urlsafe(24 * 3 // 4)

    def generate_ylu_token(self) -> str:
        """Generate Yahoo _ylu tracking token."""
        return token_urlsafe(47 * 3 // 4)

    def search_pages(
        self,
        *,
        query: str,
        region: str,
        safesearch: str,
        timelimit: str | None,
        page: int,
        max_results: int | None,
        default_max_pages: int = 5,
        **kwargs: Any,
    ) -> list[T]:
        """Run the paginated fetch/extract loop shared by the Yahoo engines."""
        results: list[T] = []
        current_page = page
        max_pages = kwargs.get("max_pages", default_max_pages)

        while current_page <= max_pages:
            payload = self.build_payload(
                query=query,
                region=region,
                safesearch=safesearch,
                timelimit=timelimit,
                page=current_page,
                **kwargs,
            )

            html_text = self.request(self.search_method, self.search_url, params=payload)
            if not html_text:
                break

            html_text = self.pre_process_html(html_text)
            page_results = self.extract_results(html_text)

            if not page_results:
                break

            results.extend(page_results)

            if max_results and len(results) >= max_results:
                break

            current_page += 1

        results = self.post_extract_results(results)

        if max_results:
            results = results[:max_results]

        return results

    def build_search_url(self, base_path: str) -> str:
        """Build search URL with tracking tokens."""
        ylt = self.generate_ylt_token()
        ylu = self.generate_ylu_token()
        return f"{self._base_url}/{base_path};_ylt={ylt};_ylu={ylu}"
