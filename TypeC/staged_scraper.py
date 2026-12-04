import asyncio
import json
import logging
import os
import re
from typing import Dict, Optional, Tuple

from curl_cffi.requests import AsyncSession
from scrapling import StealthyFetcher

from sr_common.fetcher import BrowserManager, is_permanent_network_error
from sr_common.stealth import get_browser_profile
from sr_common.utils import SystemHealthMonitor, clean_html, is_parked_domain

logger = logging.getLogger("fetcher")
_browser_ram_gate = SystemHealthMonitor(mem_threshold=90.0)

BLOCKED_RESOURCE_TYPES = frozenset(
    ["image", "stylesheet", "font", "media", "object", "texttrack", "manifest", "other"]
)

FAIL_MARKERS = (
    "enable javascript",
    "captcha",
    "access denied",
    "sgcaptcha",
    "<title>just a moment...</title>",
)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
    "Upgrade-Insecure-Requests": "1",
}


class TierCache:
    """Persists domain -> winning scrape tier ('curl', 'scrapling', 'camoufox') to JSON."""

    def __init__(self, filepath: str):
        self.filepath = filepath
        self._data: Dict[str, str] = {}
        self._dirty = False
        self.load()

    def load(self) -> None:
        if os.path.exists(self.filepath):
            try:
                with open(self.filepath, "r", encoding="utf-8") as f:
                    loaded = json.load(f)
                if isinstance(loaded, dict):
                    self._data = loaded
            except Exception as e:
                logger.warning(f"TIER_CACHE: Failed to load {self.filepath}: {e}")

    def get(self, domain: str) -> Optional[str]:
        return self._data.get(domain)

    def set(self, domain: str, tier: str) -> None:
        if self._data.get(domain) != tier:
            self._data[domain] = tier
            self._dirty = True

    async def save(self) -> None:
        if not self._dirty:
            return
        data_copy = dict(self._data)
        self._dirty = False

        def _write():
            os.makedirs(os.path.dirname(self.filepath), exist_ok=True)
            tmp = f"{self.filepath}.tmp.{os.getpid()}"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data_copy, f, indent=2)
            os.replace(tmp, self.filepath)

        try:
            await asyncio.to_thread(_write)
        except Exception as e:
            logger.warning(f"TIER_CACHE: Failed to save {self.filepath}: {e}")


def _is_dns_error(err: Exception) -> bool:
    msg = str(err).lower()
    return "(6)" in msg or "could not resolve host" in msg or "name or service not known" in msg


async def validate_scraped_html(html: str, status_code: int) -> Tuple[bool, str, str]:
    """
    Validates scraped response:
    - Fails on hard block status codes (403, 429, 503) or non-200 status
    - Accepts >= 150 clean chars on HTTP 200
    - Only treats block markers ('captcha', 'enable javascript', 'access denied', etc.)
      as a block when cleaned text is < 500 chars
    Returns (is_valid, cleaned_text, fail_reason).
    """
    if status_code in (403, 429, 503):
        return False, "", f"HTTP {status_code}"
    if status_code != 200 or not html:
        return False, "", f"HTTP {status_code or 'empty'}"

    cleaned = await clean_html(html)
    if len(cleaned) < 500:
        lower_html = html.lower()
        lower_clean = cleaned.lower()
        for marker in FAIL_MARKERS:
            if marker in lower_html or marker in lower_clean:
                return False, "", f"Blocked marker: {marker} (HTTP {status_code}, {len(cleaned)} chars)"

    if len(cleaned) < 150:
        return False, "", f"Low content ({len(cleaned)} chars < 150, HTTP {status_code})"

    return True, cleaned, "Success"


async def _try_curl(url: str, timeout_sec: float = 10.0) -> Tuple[bool, str, str, str, bool]:
    """
    Tries curl-cffi on https:// then http:// with per-request timeout.
    Returns (ok, html, clean_text, final_url_or_reason, permanent_dns_fail).
    """
    urls_to_try = [url]
    if url.startswith("https://"):
        urls_to_try.append(url.replace("https://", "http://", 1))

    last_reason = "curl failed"
    dns_failed = False

    for attempt_url in urls_to_try:
        try:
            async with AsyncSession(impersonate="chrome120") as s:
                resp = await asyncio.wait_for(
                    s.get(attempt_url, headers=DEFAULT_HEADERS, timeout=timeout_sec, verify=False),
                    timeout=timeout_sec + 1.0,
                )
            ok, cleaned, reason = await validate_scraped_html(resp.text or "", resp.status_code)
            if ok:
                return True, resp.text, cleaned, str(resp.url), False
            last_reason = reason
            if resp.status_code in (403, 429, 503):
                # WAF on HTTPS typically also blocks HTTP
                break
        except asyncio.TimeoutError:
            last_reason = f"curl timeout ({timeout_sec}s)"
        except Exception as e:
            last_reason = str(e)[:120]
            if _is_dns_error(e):
                dns_failed = True
                break
            # If https:// gets connection refused (curl 7), continue loop to try http://
            if is_permanent_network_error(e) and not attempt_url.startswith("https://"):
                break

    return False, "", "", last_reason, dns_failed


class _ScraplingSemaphore:
    """Loop-safe semaphore capping concurrent Scrapling Chromium instances to protect RAM."""

    def __init__(self, max_concurrent: int = 2):
        self._sem: Optional[asyncio.Semaphore] = None
        self.max_concurrent = max_concurrent

    def _get(self) -> asyncio.Semaphore:
        if self._sem is None:
            self._sem = asyncio.Semaphore(self.max_concurrent)
        return self._sem

    async def __aenter__(self):
        return await self._get().__aenter__()

    async def __aexit__(self, exc_type, exc_val, exc_tb):
        return await self._get().__aexit__(exc_type, exc_val, exc_tb)


SCRAPLING_SEMAPHORE = _ScraplingSemaphore(max_concurrent=2)


async def _try_scrapling(url: str, timeout_sec: float = 10.0) -> Tuple[bool, str, str, str]:
    """Tries Scrapling StealthyFetcher (capped at 2 concurrent browsers; strict RAM < 65% gate)."""
    try:
        async with SCRAPLING_SEMAPHORE:
            await _browser_ram_gate.wait_for_resources(logger=logger, timeout=120, fast_fail_ram=True)
            s_resp = await asyncio.wait_for(
                StealthyFetcher.async_fetch(url, headless=True, timeout=int(timeout_sec * 1000)),
                timeout=timeout_sec,
            )
        content = s_resp.text or ""
        if not content and hasattr(s_resp, "body") and s_resp.body:
            content = (
                s_resp.body.decode("utf-8", errors="ignore")
                if isinstance(s_resp.body, bytes)
                else str(s_resp.body)
            )
        if not content and hasattr(s_resp, "html_content") and s_resp.html_content:
            content = str(s_resp.html_content)

        ok, cleaned, reason = await validate_scraped_html(content, getattr(s_resp, "status", 0))
        if ok:
            return True, content, cleaned, str(getattr(s_resp, "url", url))
        return False, "", "", reason
    except asyncio.TimeoutError:
        return False, "", "", f"Scrapling timeout ({timeout_sec}s)"
    except Exception as e:
        return False, "", "", f"Scrapling err: {str(e)[:120]}"


async def fetch_curl_only(domain: str, tier_cache: TierCache) -> Dict:
    """
    Stage 1a (40 curl workers): Fast curl-cffi check (10s timeout starting on pickup).
    Never blocks on Scrapling or Camoufox; hands off failures to browser_q.
    """
    url = f"https://{domain}"
    cached_tier = tier_cache.get(domain)
    if cached_tier in ("scrapling", "camoufox"):
        return {"status": "needs_browser", "reason": f"tier_cache -> {cached_tier}"}

    ok, html, cleaned, info, dns_fail = await _try_curl(url, timeout_sec=10.0)
    if ok:
        parked, kw = is_parked_domain(html, cleaned)
        if parked:
            return {"status": "error", "reason": f"Parked ({kw})", "tier": "curl"}
        tier_cache.set(domain, "curl")
        return {"status": "ok", "body": cleaned, "final_url": info, "tier": "curl"}
    if dns_fail:
        return {"status": "error", "reason": f"DNS unresolvable: {info}", "tier": "curl"}
    return {"status": "needs_browser", "reason": info}


async def fetch_scrapling_then_camoufox(
    browser_mgr: BrowserManager, domain: str, tier_cache: TierCache
) -> Dict:
    """
    Stage 1b (3 browser workers): Scrapling (10s) -> Camoufox (15s nav / 20s outer).
    Timeouts start only when this worker picks up the domain from browser_q.
    """
    url = f"https://{domain}"
    cached_tier = tier_cache.get(domain)

    if cached_tier != "camoufox":
        ok, html, cleaned, info = await _try_scrapling(url, timeout_sec=10.0)
        if ok:
            parked, kw = is_parked_domain(html, cleaned)
            if parked:
                return {"status": "error", "reason": f"Parked ({kw})", "tier": "scrapling"}
            tier_cache.set(domain, "scrapling")
            return {"status": "ok", "body": cleaned, "final_url": info, "tier": "scrapling"}

    return await fetch_camoufox_tab(browser_mgr, domain, tier_cache, timeout_sec=15.0)


async def fetch_curl_then_scrapling(domain: str, tier_cache: TierCache) -> Dict:
    """
    Stage 1a worker logic: curl (10s) -> Scrapling (10s) -> hand off to camofox_q.
    Never blocks waiting for a Camoufox tab.
    """
    url = f"https://{domain}"
    cached_tier = tier_cache.get(domain)

    if cached_tier == "camoufox":
        return {"status": "needs_camoufox", "reason": "tier_cache -> camoufox"}

    last_reason = "Unknown"

    if cached_tier != "scrapling":
        ok, html, cleaned, info, dns_fail = await _try_curl(url, timeout_sec=10.0)
        if ok:
            parked, kw = is_parked_domain(html, cleaned)
            if parked:
                return {"status": "error", "reason": f"Parked ({kw})", "tier": "curl"}
            tier_cache.set(domain, "curl")
            return {"status": "ok", "body": cleaned, "final_url": info, "tier": "curl"}
        if dns_fail:
            return {"status": "error", "reason": f"DNS unresolvable: {info}", "tier": "curl"}
        last_reason = info

    ok, html, cleaned, info = await _try_scrapling(url, timeout_sec=10.0)
    if ok:
        parked, kw = is_parked_domain(html, cleaned)
        if parked:
            return {"status": "error", "reason": f"Parked ({kw})", "tier": "scrapling"}
        tier_cache.set(domain, "scrapling")
        return {"status": "ok", "body": cleaned, "final_url": info, "tier": "scrapling"}

    last_reason = info or last_reason
    return {"status": "needs_camoufox", "reason": last_reason}


async def _block_heavy_resources(route) -> None:
    if route.request.resource_type in BLOCKED_RESOURCE_TYPES:
        await route.abort()
    else:
        await route.continue_()


async def fetch_camoufox_tab(
    browser_mgr: BrowserManager, domain: str, tier_cache: TierCache, timeout_sec: float = 15.0
) -> Dict:
    """
    Stage 1b Camoufox worker logic (1 dedicated tab per worker, no semaphore).
    Blocks images, CSS, fonts, and video; waits for domcontentloaded; hard 15s timeout;
    always closes tab & context in finally.
    """
    url = f"https://{domain}"
    try:
        await _browser_ram_gate.wait_for_resources(logger=logger, timeout=120, fast_fail_ram=True)
        b_instance = await browser_mgr.get_browser()
    except Exception as e:
        return {"status": "error", "reason": f"Camoufox launch failed: {str(e)[:120]}", "tier": "camoufox"}

    profile = get_browser_profile("windows")
    screen_res = {"width": profile["screen_resolution"][0], "height": profile["screen_resolution"][1]}

    async def _run() -> Dict:
        ctx = None
        page = None
        try:
            ctx = await b_instance.new_context(
                ignore_https_errors=True,
                screen=screen_res,
                viewport=screen_res,
                device_scale_factor=profile["device_scale_factor"],
                user_agent=profile["user_agent"],
            )
            page = await ctx.new_page()
            await page.route("**/*", _block_heavy_resources)
            resp = await page.goto(url, wait_until="domcontentloaded", timeout=int(timeout_sec * 1000))
            status_code = resp.status if resp else 0
            content = await page.content()
            final_url = str(page.url)

            ok, cleaned, reason = await validate_scraped_html(content, status_code)
            if ok:
                parked, kw = is_parked_domain(content, cleaned)
                if parked:
                    return {"status": "error", "reason": f"Parked ({kw})", "tier": "camoufox"}
                tier_cache.set(domain, "camoufox")
                return {"status": "ok", "body": cleaned, "final_url": final_url, "tier": "camoufox"}
            return {"status": "error", "reason": reason, "tier": "camoufox"}
        finally:
            if page:
                try:
                    await asyncio.wait_for(page.close(), timeout=2.0)
                except Exception:
                    pass
            if ctx:
                try:
                    await asyncio.wait_for(ctx.close(), timeout=3.0)
                except Exception:
                    pass

    outer_timeout = timeout_sec + 5.0
    try:
        return await asyncio.wait_for(_run(), timeout=outer_timeout)
    except asyncio.TimeoutError:
        return {"status": "error", "reason": f"Camoufox timeout ({outer_timeout}s)", "tier": "camoufox"}
    except Exception as e:
        return {"status": "error", "reason": f"Camoufox err: {str(e)[:120]}", "tier": "camoufox"}

