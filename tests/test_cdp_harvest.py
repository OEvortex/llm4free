"""Tests for the CDP cookie-harvest helper.

The browser itself is stubbed: these cover the filtering/dedup logic and the
session lifecycle (always closed, even on failure).
"""

from __future__ import annotations

import llm4free.browser_requests.cdp as cdp


class _FakeSession:
    def __init__(self, cookies, fail=False):
        self._cookies = cookies
        self._fail = fail
        self.closed = False
        self.started = False
        self.navigated = None

    def start(self):
        self.started = True

    def navigate(self, url, force=False):
        self.navigated = url

    def get_cookies_list(self, urls=None):
        return self._cookies

    def close(self):
        self.closed = True


def test_harvest_cookies_filters_by_domain(monkeypatch):
    fake = _FakeSession(
        [
            {"name": "cf_clearance", "value": "v1", "domain": ".perchance.org"},
            {"name": "other", "value": "v2", "domain": ".example.com"},
        ]
    )
    monkeypatch.setattr(cdp, "SyncCDPSession", lambda **kw: fake)

    got = cdp.harvest_cookies(
        "https://perchance.org/x", domains=["perchance.org"], wait=0, timeout=5
    )
    assert got == {"cf_clearance": "v1"}
    assert fake.started and fake.navigated == "https://perchance.org/x"
    assert fake.closed


def test_harvest_cookies_returns_all_without_domain_filter(monkeypatch):
    fake = _FakeSession(
        [
            {"name": "a", "value": "1", "domain": ".a.com"},
            {"name": "b", "value": "2", "domain": ".b.com"},
        ]
    )
    monkeypatch.setattr(cdp, "SyncCDPSession", lambda **kw: fake)

    got = cdp.harvest_cookies("https://a.com", wait=0, timeout=5)
    assert got == {"a": "1", "b": "2"}


def test_harvest_cookies_closes_session_on_error(monkeypatch):
    fake = _FakeSession([], fail=True)

    def _boom(url, force=False):
        raise RuntimeError("nav failed")

    fake.navigate = _boom  # type: ignore[method-assign]
    monkeypatch.setattr(cdp, "SyncCDPSession", lambda **kw: fake)

    try:
        cdp.harvest_cookies("https://a.com", wait=0, timeout=5)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError")
    assert fake.closed
