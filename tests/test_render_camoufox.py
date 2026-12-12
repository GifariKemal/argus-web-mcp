"""The Camoufox (Firefox) rung: last attempt once both Chromium tiers hit a challenge."""

import types

import pytest

import argus.fetch.render as r
from argus.fetch.render import BrowserPool
from argus.fetch.static import FetchError

WALL = "<title>Just a moment...</title>"
REAL = "<article>" + "real content " * 40 + "</article>"


async def _public(host, port, timeout=None):
    return ["93.184.216.34"]


class _Crawler:
    def __init__(self, html=WALL, status=403):
        self.res = types.SimpleNamespace(success=True, html=html, status_code=status,
                                         url="http://x/", screenshot=None, error_message="")
        self.calls = 0

    async def arun(self, url, config=None):
        self.calls += 1
        return self.res


class _Page:
    def __init__(self, htmls, status=200, url="http://example.com/after"):
        self.htmls, self.url, self.status = list(htmls), url, status
        self.main_frame, self.cb = object(), None

    def on(self, event, cb):
        self.cb = cb

    async def goto(self, url, **kw):
        if self.cb:  # the main-frame document answered with this status
            req = types.SimpleNamespace(is_navigation_request=lambda: True)
            self.cb(types.SimpleNamespace(status=self.status, frame=self.main_frame, request=req))

    async def content(self):
        return self.htmls.pop(0) if len(self.htmls) > 1 else self.htmls[0]


class _Ctx:
    def __init__(self, page):
        self.page, self.closed = page, False

    async def new_page(self):
        return self.page

    async def close(self):
        self.closed = True


class _Browser:
    def __init__(self, *htmls, **page_kw):
        self.ctx = _Ctx(_Page(htmls, **page_kw))

    async def new_context(self):
        return self.ctx

    def is_connected(self):
        return True


@pytest.fixture
def pool(monkeypatch):
    p = BrowserPool()
    p._crawler = _Crawler()
    stealth = _Crawler()

    async def ensure_stealth():
        return stealth

    monkeypatch.setattr(p, "_ensure_stealth", ensure_stealth)
    monkeypatch.setattr(r, "aresolve_and_validate", _public)
    monkeypatch.setattr(r, "_CAMOUFOX_ON", True)
    monkeypatch.setattr(r.asyncio, "sleep", _no_sleep)  # the wait loop polls once a second
    return p


async def _no_sleep(_):
    return None


def _use(pool, monkeypatch, browser):
    async def ensure():
        return browser

    monkeypatch.setattr(pool, "_ensure_camoufox", ensure)


async def test_adopts_camoufox_when_both_chromium_tiers_are_walled(pool, monkeypatch):
    b = _Browser(WALL, WALL, REAL)  # the challenge clears on the third poll
    _use(pool, monkeypatch, b)
    out = await pool.render("http://example.com/")
    assert out["render_tier"] == "camoufox" and "real content" in out["html"]
    assert out["final_url"] == "http://example.com/after" and b.ctx.closed


async def test_still_walled_keeps_the_original_antibot_error(pool, monkeypatch):
    _use(pool, monkeypatch, _Browser(WALL))
    monkeypatch.setattr(r, "_CAMOUFOX_BUDGET_S", 0)  # one poll, then give up
    with pytest.raises(FetchError) as ei:
        await pool.render("http://example.com/")
    assert ei.value.code == "blocked_by_antibot"


async def test_launch_failure_is_swallowed(pool, monkeypatch):
    async def boom():
        raise FetchError("render_failed", "camoufox launch failed")

    monkeypatch.setattr(pool, "_ensure_camoufox", boom)
    with pytest.raises(FetchError) as ei:
        await pool.render("http://example.com/")
    assert ei.value.code == "blocked_by_antibot"  # not the launch error


@pytest.mark.parametrize("kw", [{"screenshot": True}, {"actions": ["x"]}, {"wait_for": "css:p"}])
async def test_skipped_for_requests_firefox_cannot_honour(pool, monkeypatch, kw):
    async def never():
        raise AssertionError("camoufox must not start")

    monkeypatch.setattr(pool, "_ensure_camoufox", never)
    try:
        await pool.render("http://example.com/", **kw)
    except FetchError:
        pass  # a screenshot of the wall is returned, the others raise: both fine


async def test_kill_switch_and_missing_package(pool, monkeypatch):
    async def never():
        raise AssertionError("camoufox must not start")

    monkeypatch.setattr(pool, "_ensure_camoufox", never)
    monkeypatch.setattr(r, "_CAMOUFOX_ON", False)
    assert await pool._camoufox_render("http://example.com/", 30) is None

    monkeypatch.setattr(r, "_CAMOUFOX_ON", True)

    async def no_pkg():
        raise ImportError("camoufox")

    monkeypatch.setattr(pool, "_ensure_camoufox", no_pkg)
    assert await pool._camoufox_render("http://example.com/", 30) is None


async def test_error_status_is_not_content(pool, monkeypatch):
    """A plain 403/404 page, or the empty page Firefox shows for the egress proxy's refusal,
    carries no challenge marker: only the status says it is not the page."""
    _use(pool, monkeypatch, _Browser(REAL, status=403))
    monkeypatch.setattr(r, "_CAMOUFOX_BUDGET_S", 0)
    with pytest.raises(FetchError) as ei:
        await pool.render("http://example.com/")
    assert ei.value.code == "blocked_by_antibot"


async def test_landing_on_an_internal_host_is_ssrf_blocked(pool, monkeypatch):
    from argus.security.ssrf import SSRFError

    async def gate(host, port, timeout=None):
        if host == "127.0.0.1":
            raise SSRFError("internal")
        return ["93.184.216.34"]

    monkeypatch.setattr(r, "aresolve_and_validate", gate)
    _use(pool, monkeypatch, _Browser(REAL, url="http://127.0.0.1:8080/"))
    with pytest.raises(SSRFError):
        await pool.render("http://example.com/")


async def test_plain_failure_is_not_retried_in_firefox(pool, monkeypatch):
    """A DNS error or navigation timeout is not an anti-bot wall: no 30 s Firefox attempt."""
    async def never():
        raise AssertionError("camoufox must not start")

    down = _Crawler(html="", status=None)
    down.res.success, down.res.error_message = False, "net::ERR_NAME_NOT_RESOLVED"
    pool._crawler = down

    async def ensure_stealth():
        return down

    monkeypatch.setattr(pool, "_ensure_stealth", ensure_stealth)
    monkeypatch.setattr(pool, "_ensure_camoufox", never)
    with pytest.raises(FetchError) as ei:
        await pool.render("http://example.com/")
    assert ei.value.code == "render_failed"


async def test_dead_firefox_is_relaunched(monkeypatch):
    import sys

    launches = []

    class _Dead:
        def is_connected(self):
            return False

    class _Cam:
        def __init__(self, **kw):
            launches.append(kw)
            self.browser = _Browser(REAL) if len(launches) > 1 else _Dead()

        async def __aenter__(self):
            return self.browser

        async def __aexit__(self, *a):
            pass

    async def fake_proxy():
        return "http://127.0.0.1:1"

    monkeypatch.setitem(sys.modules, "camoufox.async_api",
                        types.SimpleNamespace(AsyncCamoufox=_Cam))
    monkeypatch.setattr(r, "proxy_url", fake_proxy)
    pool = BrowserPool()
    first = await pool._ensure_camoufox()
    second = await pool._ensure_camoufox()  # the first one reports disconnected
    assert isinstance(first, _Dead) and isinstance(second, _Browser) and len(launches) == 2
    # the Firefox flags the SSRF gate relies on are passed at launch
    kw = launches[0]
    assert kw["firefox_user_prefs"]["network.proxy.allow_hijacking_localhost"] is True
    assert kw["firefox_user_prefs"]["network.proxy.no_proxies_on"] == ""
    assert kw["proxy"] == {"server": "http://localhost:1"} and kw["block_webrtc"] is True
    # a localhost proxy keeps Camoufox's no-geoip warning quiet; os matches the fonts kept
    assert kw["os"] == "linux"
    # closing "only" a browser that was already replaced leaves the healthy one alone
    await pool._close_camoufox(only=first)
    assert pool._camoufox is not None
    await pool._close_camoufox()
    assert pool._camoufox is None
