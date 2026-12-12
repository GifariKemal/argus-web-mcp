"""Browser render tier - a single shared Chromium (Crawl4AI) + a semaphore.

One browser is launched in the server lifespan; each render uses a fresh page,
bounded by an asyncio.Semaphore (RAM guard). Every Chromium connection - navigation,
redirect hop, subresource, page JS, WebSocket - goes through the loopback egress proxy
(security/egress.py), which runs the same SSRF gate as the httpx tier and dials the
validated IP. Before 0.4.20 only the seed URL was checked, and a public 302 to an internal
service came back through scrape.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import time
from urllib.parse import urlsplit

from ..models import record_stage
from ..security.egress import guarded_browser_config, proxy_url
from ..security.ssrf import DNSError, SSRFError, aresolve_and_validate, validate_url
from .static import _DEFAULT_PORTS, FetchError, _looks_blocked

__all__ = ["BrowserPool", "_looks_blocked"]  # _looks_blocked lives in static.py since 0.4.28

# Outer wall-clock grace on top of Crawl4AI's own page_timeout: if Playwright/CDP wedges
# (browser crash, hung pipe) page_timeout never fires and the semaphore permit would be
# held forever - 4 wedged renders permanently kill the browser tier. Monkeypatchable in tests.
_RENDER_GRACE_S = 15.0

# Camoufox (Firefox) rung: wall clock for navigation plus waiting out a managed challenge.
# Measured 2026-12-12 from the primary server: it opened glassdoor and indeed, which both
# Chromium tiers (and a cf_clearance replay over httpx) could not. Kill switch: ARGUS_CAMOUFOX=0.
_CAMOUFOX_BUDGET_S = 30.0
_CAMOUFOX_ON = os.environ.get("ARGUS_CAMOUFOX", "1") != "0"

# Playwright/crawl4ai error text once the Chromium process is gone (crash, OOM kill).
_DEAD_MARKERS = ("has been closed", "browser has disconnected", "target closed")


def _browser_dead(res) -> bool:
    msg = (getattr(res, "error_message", "") or "").lower()
    return not getattr(res, "success", True) and any(m in msg for m in _DEAD_MARKERS)


async def _raise_if_landed_internal(landed: str | None, asked: str) -> None:
    """Raise SSRFError when a failed render ended on a host the SSRF gate refuses. Nothing
    reached it (the egress proxy refused the hop); this only names the cause correctly."""
    if not landed or landed == asked:
        return
    try:  # the landing URL comes from the page; a malformed one is not a finding
        parts = urlsplit(landed)
        port = parts.port or _DEFAULT_PORTS.get(parts.scheme)
    except ValueError:
        return
    if parts.scheme not in _DEFAULT_PORTS or not parts.hostname:
        return  # about:blank, chrome-error://: not a navigation target
    with contextlib.suppress(DNSError):  # unresolvable is not an SSRF finding
        await aresolve_and_validate(parts.hostname, port)


class BrowserPool:
    def __init__(self, concurrency: int = 4) -> None:
        self._crawler = None
        self._stealth = None  # lazy stealth crawler - started only on first anti-bot block
        self._camoufox = None  # lazy (AsyncCamoufox, Browser): last rung after both Chromium tiers
        self._camoufox_lock = asyncio.Lock()
        self._concurrency = concurrency
        self._sem = asyncio.Semaphore(concurrency)
        self._stealth_lock = asyncio.Lock()  # serialize lazy stealth init (audit R5)
        self._restart_lock = asyncio.Lock()  # one relaunch even if many renders see it die

    @property
    def active_contexts(self) -> int:
        """In-flight pages = concurrency minus available semaphore permits (OOM early-warning)."""
        return self._concurrency - self._sem._value

    async def start(self) -> None:
        from crawl4ai import AsyncWebCrawler

        # Started before it is published: a render must never see a half-started crawler
        # (crawl4ai would start it a second time and leak a Chromium).
        crawler = AsyncWebCrawler(
            config=await guarded_browser_config(headless=True, verbose=False)
        )
        await crawler.start()
        self._crawler = crawler

    def alive(self, crawler=None) -> bool:
        """False once the Chromium behind ``crawler`` (default: the shared one) has exited.
        Unknown -> True: a crawl4ai internals change must not flip health by itself."""
        crawler = self._crawler if crawler is None else crawler
        browser = getattr(getattr(getattr(crawler, "crawler_strategy", None),
                                  "browser_manager", None), "browser", None)
        is_connected = getattr(browser, "is_connected", None)
        return crawler is not None and (is_connected is None or bool(is_connected()))

    async def _restart_normal(self, dead) -> None:
        """Relaunch the shared Chromium after it died. Before 0.4.21 a crash or OOM kill
        left every render failing until the next deploy, with /health still ok."""
        async with self._restart_lock:
            if self._crawler is not dead:  # another render already relaunched it
                return
            try:
                async with asyncio.timeout(10):  # a hung close must not pin the lock
                    await dead.close()
            except Exception:  # noqa: BLE001, S110 - the process is already gone
                pass
            await self.start()

    async def stop(self) -> None:
        try:
            for attr in ("_crawler", "_stealth"):
                c = getattr(self, attr)
                if c is not None:
                    await c.close()
                    setattr(self, attr, None)
        finally:  # a Chromium close error must not leave Firefox and Xvfb running
            await self._close_camoufox()

    async def _ensure_stealth(self):
        """Lazily start a stealth Chromium (Crawl4AI enable_stealth -> Patchright tier).

        Lock + double-check so two concurrent blocked renders start it exactly once
        (else one Chromium leaks - audit R5).
        """
        if self._stealth is None:
            async with self._stealth_lock:
                if self._stealth is None:
                    from crawl4ai import AsyncWebCrawler

                    crawler = AsyncWebCrawler(
                        config=await guarded_browser_config(
                            headless=True, verbose=False, enable_stealth=True
                        )
                    )
                    try:
                        await crawler.start()
                    except Exception as e:  # noqa: BLE001 - Playwright/OS launch errors
                        # A raw launch error would reach the client unsanitised (tools only
                        # catch FetchError); the half-started browser must not leak either.
                        with contextlib.suppress(Exception):
                            await crawler.close()
                        raise FetchError("render_failed", "stealth launch failed") from e
                    self._stealth = crawler
        return self._stealth

    async def _recycle_stealth(self) -> None:
        """Close and drop a wedged stealth crawler so the next call re-inits a fresh one.

        Only the STEALTH tier is recycled: it has a lazy re-init path (_ensure_stealth),
        whereas the normal _crawler has none - nulling it would make render() raise
        "browser pool not started" until lifespan restart. Best-effort; close errors are
        swallowed (the handle is already presumed wedged)."""
        async with self._stealth_lock:
            crawler, self._stealth = self._stealth, None
        if crawler is not None:
            try:
                await crawler.close()
            except Exception:  # noqa: BLE001, S110 - handle is wedged; nothing better to do
                pass

    async def _ensure_camoufox(self):
        """Lazily start Camoufox (stealth Firefox). Every connection goes through the same
        loopback egress proxy as Chromium. Firefox bypasses loopback by default, so the two
        prefs below put 127.0.0.1/localhost behind the SSRF gate too; WebRTC is off."""
        async with self._camoufox_lock:
            if self._camoufox is not None and not self._camoufox[1].is_connected():
                dead, self._camoufox = self._camoufox, None  # crashed or OOM-killed: relaunch
                with contextlib.suppress(Exception):
                    await dead[0].__aexit__(None, None, None)
            if self._camoufox is None:
                from camoufox.async_api import AsyncCamoufox

                # os="linux" is the host's own identity (what the probes ran as): stock canvas,
                # no noise, and the image keeps only the font groups Linux reads (Dockerfile).
                # The proxy is addressed as "localhost": Camoufox warns about a proxy without
                # geoip unless it is a localhost one, and our loopback egress gate is exactly
                # that (the warning has no off switch).
                cm = AsyncCamoufox(
                    headless="virtual", humanize=True, block_webrtc=True, os="linux",
                    proxy={"server": (await proxy_url()).replace("127.0.0.1", "localhost")},
                    firefox_user_prefs={
                        "network.proxy.allow_hijacking_localhost": True,
                        "network.proxy.no_proxies_on": "",
                    },
                )
                try:
                    browser = await cm.__aenter__()
                except Exception as e:  # noqa: BLE001 - launch errors must not leak raw
                    raise FetchError("render_failed", "camoufox launch failed") from e
                self._camoufox = (cm, browser)
            return self._camoufox[1]

    async def _close_camoufox(self, only=None) -> None:
        """Close the shared Firefox. ``only``: close it just if it is still that browser, so a
        render that timed out cannot kill a healthy one another render relaunched."""
        async with self._camoufox_lock:
            if only is not None and (self._camoufox is None or self._camoufox[1] is not only):
                return
            cam, self._camoufox = self._camoufox, None
        if cam is not None:
            with contextlib.suppress(Exception):  # wedged or already gone
                async with asyncio.timeout(10):
                    await cam[0].__aexit__(None, None, None)

    async def _camoufox_render(self, url: str, timeout: float) -> dict | None:
        """One Camoufox attempt at a walled URL. Returns a render dict, or None when the
        tier is off, missing, failed, or the page is still a challenge: the caller then
        reports the original block, never this tier's error. Raises SSRFError if the page
        ended on a host the SSRF gate refuses."""
        if not _CAMOUFOX_ON:
            return None
        budget = min(timeout, _CAMOUFOX_BUDGET_S)
        deadline = time.monotonic() + budget  # one clock for navigation and challenge wait
        browser = None
        try:
            async with self._sem, asyncio.timeout(budget + _RENDER_GRACE_S):
                browser = await self._ensure_camoufox()
                ctx = await browser.new_context()
                try:
                    page = await ctx.new_page()
                    status: list[int] = []  # status of the latest main-frame document

                    def on_response(resp):
                        if resp.frame is page.main_frame and resp.request.is_navigation_request():
                            status[:] = [resp.status]

                    page.on("response", on_response)
                    await page.goto(url, wait_until="domcontentloaded",
                                    timeout=max(1.0, deadline - time.monotonic()) * 1000)
                    while True:  # a managed challenge clears itself after a few seconds
                        code = status[0] if status else None
                        try:
                            html = await page.content()
                        except Exception:  # noqa: BLE001 - mid-navigation: the challenge redirects
                            html = None
                        # An error status is not content: Chromium's tiers see it too, and the
                        # egress proxy's refusal of an internal hop renders as an empty page.
                        if html is not None and (code or 200) < 400 and not _looks_blocked(
                                html, code):
                            await _raise_if_landed_internal(page.url, url)
                            record_stage("fetch.camoufox_ok")
                            return {"final_url": page.url or url, "html": html,
                                    "screenshot": None, "render_tier": "camoufox"}
                        if time.monotonic() >= deadline:
                            break
                        await asyncio.sleep(1)
                finally:
                    with contextlib.suppress(Exception):
                        async with asyncio.timeout(5):  # a wedged Firefox must not pin the permit
                            await ctx.close()
        except SSRFError:
            raise
        except ImportError:  # image without camoufox (dev venv): tier simply absent
            return None
        except Exception as e:  # noqa: BLE001 - FetchError, Playwright, timeout: all "no luck"
            if isinstance(e, TimeoutError):
                await self._close_camoufox(only=browser)  # wedged: the next call relaunches
            record_stage("fetch.camoufox_fail")
            return None
        record_stage("fetch.camoufox_blocked")
        return None

    async def _bounded_arun(self, crawler, url: str, cfg, timeout: float, *,
                            recycle_stealth: bool = False):
        """``crawler.arun`` with an outer stdlib deadline so a wedged Chromium/CDP pipe
        cannot hold a semaphore permit forever. Crawl4AI's page_timeout stays the primary
        mechanism; the +_RENDER_GRACE_S outer bound fires only when it already failed to.

        ``recycle_stealth`` recycles the wedged stealth crawler on timeout so one wedge
        no longer poisons the anti-bot tier until process restart (self-healing)."""
        try:
            async with asyncio.timeout(timeout + _RENDER_GRACE_S):
                return await crawler.arun(url, config=cfg)
        except TimeoutError as e:
            if recycle_stealth:
                await self._recycle_stealth()
            raise FetchError(
                "render_failed",
                f"render exceeded {timeout + _RENDER_GRACE_S:.0f}s (browser wedged?)",
            ) from e

    async def render(
        self,
        url: str,
        *,
        wait_for: str | None = None,
        actions: list | None = None,
        screenshot: bool = False,
        timeout: float = 45,
        stealth: bool = False,
    ) -> dict:
        """Render ``url`` in a fresh page. Escalates to the stealth tier on an anti-bot block.

        Returns ``{final_url, html, screenshot, render_tier}``. Screenshots are full-page
        (Crawl4AI default); a viewport-clip path is intentionally not wired (ponytail: add when
        a concrete need appears; Crawl4AI viewport is browser-level).
        """
        from crawl4ai import CacheMode, CrawlerRunConfig

        validate_url(url)
        parts = urlsplit(url)
        await aresolve_and_validate(parts.hostname, parts.port or _DEFAULT_PORTS[parts.scheme])

        if self._crawler is None:
            raise FetchError("render_failed", "browser pool not started")

        cfg = CrawlerRunConfig(
            cache_mode=CacheMode.BYPASS,
            screenshot=screenshot,
            wait_for=wait_for,
            page_timeout=int(timeout * 1000),
            js_code=actions or None,
            # Default True re-enables crawl4ai's console logger per run (BrowserConfig's
            # verbose=False alone does not stick), flooding the log with per-URL lines and
            # source dumps. Failures still surface through argus.fetch.
            verbose=False,
        )

        tier = "stealth" if stealth else "normal"
        async with self._sem:
            # Launching the second Chromium inside the permit keeps it under the RAM guard.
            crawler = await self._ensure_stealth() if stealth else self._crawler
            res = await self._bounded_arun(crawler, url, cfg, timeout, recycle_stealth=stealth)
            # Page errors say "closed" too (window.close, a crashed tab); only relaunch
            # when the browser process itself is confirmed gone.
            if _browser_dead(res) and not self.alive(crawler):
                if stealth:
                    await self._recycle_stealth()  # next stealth call re-inits it
                else:
                    try:
                        await self._restart_normal(crawler)
                        res = await self._bounded_arun(self._crawler, url, cfg, timeout)
                    except FetchError:
                        raise
                    except Exception as e:  # noqa: BLE001 - relaunch failed; surface as render
                        raise FetchError("render_failed", "browser relaunch failed") from e

        # Auto-escalate to the stealth tier once on an anti-bot block. The verdict is
        # computed once and reused: _looks_blocked scans the page each time.
        blocked = not res.success or _looks_blocked(
            getattr(res, "html", ""), getattr(res, "status_code", None)
        )
        if not stealth and blocked:
            async with self._sem:
                stealth_crawler = await self._ensure_stealth()
                res2 = await self._bounded_arun(
                    stealth_crawler, url, cfg, timeout, recycle_stealth=True
                )
            # Adopt the stealth result only if it is BOTH successful and not itself a
            # challenge page - a 200 "Just a moment..." must not replace res silently.
            if res2.success and not _looks_blocked(
                getattr(res2, "html", ""), getattr(res2, "status_code", None)
            ):
                res, tier, blocked = res2, "stealth", False
            else:  # discarded, but if it ended on an internal host that is the real cause
                await _raise_if_landed_internal(getattr(res2, "redirected_url", None), url)

        # Last rung: Firefox (Camoufox). Skipped for requests it cannot honour (it returns
        # HTML only: no screenshot, no page actions, no wait_for).
        if blocked and not (screenshot or actions or wait_for) and _looks_blocked(
                getattr(res, "html", ""), getattr(res, "status_code", None)):
            cam = await self._camoufox_render(url, timeout)
            if cam is not None:
                return cam

        # A redirect to an internal host is refused by the egress proxy and lands here as a
        # failed or blocked page; say ssrf_blocked, which callers do not retry.
        if blocked:
            await _raise_if_landed_internal(getattr(res, "redirected_url", None), url)

        if not res.success:
            code = "blocked_by_antibot" if _looks_blocked(
                getattr(res, "html", ""), getattr(res, "status_code", None)
            ) else "render_failed"
            raise FetchError(code, res.error_message or "render failed")
        # Truthfulness gate: a success=True result that is still a challenge page (both
        # tiers blocked, or the direct stealth path hit a wall) must surface as
        # blocked_by_antibot - never as content. Callers (fetch core) then fall through
        # to their static/Wayback ladder instead of extracting "Verify you are human".
        # EXCEPTION: a screenshot request returns whatever was captured - "show me what
        # the page looks like" is legitimate even for a challenge page, and the PNG is
        # already in hand.
        if not screenshot and blocked:
            raise FetchError(
                "blocked_by_antibot", "challenge page persists after stealth escalation"
            )
        return {
            # res.url is the URL we asked for; redirected_url is where the page landed.
            "final_url": getattr(res, "redirected_url", None) or res.url or url,
            "html": res.html,
            "screenshot": res.screenshot if screenshot else None,
            "render_tier": tier,
        }
