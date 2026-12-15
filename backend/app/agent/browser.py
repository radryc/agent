"""Optional Playwright headless browser tools with SSRF route interception."""

from __future__ import annotations

import logging
import time
import uuid
from dataclasses import dataclass
from pathlib import Path

from app.agent.turn_context import get_turn_context, mark_untrusted_web_seen
from app.agent.web import html_to_markdown, validate_public_url
from app.config import runtime_bool

logger = logging.getLogger(__name__)

_IDLE_TTL_SECONDS = 300.0
_MEDIA_DIR = Path("/data/media")


async def _ssrf_route_handler(route) -> None:
    """Playwright context.route interceptor that blocks private/loopback/link-local targets."""
    url = str(getattr(route.request, "url", "") or "")
    if url.startswith(("http://", "https://")):
        err = await validate_public_url(url)
        if err:
            logger.warning("Playwright blocked non-public URL %s: %s", url, err)
            await route.abort("blockedbyclient")
            return
    elif not url.startswith(("about:", "data:", "blob:")):
        await route.abort("blockedbyclient")
        return
    await route.continue_()


@dataclass
class _BrowserSession:
    context: object
    page: object
    last_used: float


class BrowserSessionManager:
    """Manages per-session Playwright contexts with idle TTL eviction."""

    def __init__(self) -> None:
        self._playwright = None
        self._browser = None
        self._sessions: dict[str, _BrowserSession] = {}

    async def _ensure_browser(self):
        if self._browser is not None:
            return self._browser
        try:
            from playwright.async_api import async_playwright  # type: ignore
        except ImportError as exc:
            raise RuntimeError(
                "Playwright is not installed. Install with `pip install playwright && playwright install chromium`."
            ) from exc
        self._playwright = await async_playwright().start()
        self._browser = await self._playwright.chromium.launch(headless=True)
        return self._browser

    async def _evict_idle(self) -> None:
        now = time.monotonic()
        expired = [sid for sid, sess in self._sessions.items() if now - sess.last_used > _IDLE_TTL_SECONDS]
        for sid in expired:
            sess = self._sessions.pop(sid, None)
            if sess is not None:
                try:
                    await sess.context.close()
                except Exception:
                    pass

    async def get_page(self, session_id: str):
        await self._evict_idle()
        sid = session_id or "default"
        existing = self._sessions.get(sid)
        if existing is not None:
            existing.last_used = time.monotonic()
            return existing.page
        browser = await self._ensure_browser()
        context = await browser.new_context(viewport={"width": 1280, "height": 800})
        await context.route("**/*", _ssrf_route_handler)
        page = await context.new_page()
        self._sessions[sid] = _BrowserSession(context=context, page=page, last_used=time.monotonic())
        return page

    async def close_all(self) -> None:
        for sess in list(self._sessions.values()):
            try:
                await sess.context.close()
            except Exception:
                pass
        self._sessions.clear()
        if self._browser is not None:
            try:
                await self._browser.close()
            except Exception:
                pass
            self._browser = None
        if self._playwright is not None:
            try:
                await self._playwright.stop()
            except Exception:
                pass
            self._playwright = None


_manager = BrowserSessionManager()


def _check_enabled() -> str | None:
    if not runtime_bool("assistant_browser_enabled", default=False):
        return "Error: headless browser is disabled. Enable `assistant_browser_enabled=true` in settings."
    return None


def _current_session_id() -> str:
    ctx = get_turn_context()
    return ctx.session_id if ctx and ctx.session_id else "default"


async def _tool_browser_open(args: dict) -> str:
    disabled = _check_enabled()
    if disabled:
        return disabled
    url = str(args.get("url", "") or "").strip()
    if not url:
        return "Error: url is required"
    err = await validate_public_url(url)
    if err:
        return err
    wait_until = str(args.get("wait_until", "domcontentloaded") or "domcontentloaded")
    try:
        page = await _manager.get_page(_current_session_id())
        await page.goto(url, wait_until=wait_until, timeout=30000)
        mark_untrusted_web_seen()
        title = await page.title()
        html = await page.content()
        md, _ = html_to_markdown(html, base_url=page.url)
        return f"URL: {page.url}\nTitle: {title}\nContent:\n{md[:12000]}"
    except Exception as exc:
        return f"Browser open failed: {exc}"


async def _tool_browser_snapshot(args: dict) -> str:
    disabled = _check_enabled()
    if disabled:
        return disabled
    try:
        max_chars = max(500, min(int(args.get("max_chars", 12000) or 12000), 30000))
    except (TypeError, ValueError):
        max_chars = 12000
    try:
        page = await _manager.get_page(_current_session_id())
        mark_untrusted_web_seen()
        title = await page.title()
        html = await page.content()
        md, _ = html_to_markdown(html, base_url=page.url)
        return f"URL: {page.url}\nTitle: {title}\nContent:\n{md[:max_chars]}"
    except Exception as exc:
        return f"Browser snapshot failed: {exc}"


async def _tool_browser_click(args: dict) -> str:
    disabled = _check_enabled()
    if disabled:
        return disabled
    selector = str(args.get("selector", "") or args.get("ref_or_selector", "") or "").strip()
    if not selector:
        return "Error: selector is required"
    try:
        page = await _manager.get_page(_current_session_id())
        await page.click(selector, timeout=10000)
        await page.wait_for_load_state("domcontentloaded", timeout=10000)
        mark_untrusted_web_seen()
        return f"Clicked {selector}. Current URL: {page.url} (Title: {await page.title()})"
    except Exception as exc:
        return f"Browser click failed: {exc}"


async def _tool_browser_type(args: dict) -> str:
    disabled = _check_enabled()
    if disabled:
        return disabled
    selector = str(args.get("selector", "") or args.get("ref_or_selector", "") or "").strip()
    text = str(args.get("text", "") or "")
    submit = str(args.get("submit", False)).strip().lower() in {"true", "1", "yes"}
    if not selector:
        return "Error: selector is required"
    try:
        page = await _manager.get_page(_current_session_id())
        await page.fill(selector, text, timeout=10000)
        if submit:
            await page.press(selector, "Enter")
            await page.wait_for_load_state("domcontentloaded", timeout=10000)
        mark_untrusted_web_seen()
        return f"Typed into {selector}. Current URL: {page.url}"
    except Exception as exc:
        return f"Browser type failed: {exc}"


async def _tool_browser_screenshot(args: dict) -> str:
    disabled = _check_enabled()
    if disabled:
        return disabled
    full_page = str(args.get("full_page", False)).strip().lower() in {"true", "1", "yes"}
    try:
        page = await _manager.get_page(_current_session_id())
        _MEDIA_DIR.mkdir(parents=True, exist_ok=True)
        filename = f"browser-{uuid.uuid4().hex[:12]}.png"
        out_path = _MEDIA_DIR / filename
        await page.screenshot(path=str(out_path), full_page=full_page)
        return f"![browser screenshot](/api/media/{filename})"
    except Exception as exc:
        return f"Browser screenshot failed: {exc}"


def register_browser_tools() -> None:
    from app.agent.tools import Skill, register

    register(Skill(
        name="browser_open",
        category="web",
        description="Open a public URL in a headless Chromium browser (for JS-rendered SPAs) and return readable Markdown.",
        parameters={"url": "Full http(s) URL", "wait_until": "domcontentloaded (default) or networkidle"},
        status_prefix="Opening in browser",
        handler=_tool_browser_open,
    ))
    register(Skill(
        name="browser_snapshot",
        category="web",
        description="Capture readable Markdown from the current headless browser page.",
        parameters={"max_chars": "Max characters to return (default 12000)"},
        status_prefix="Reading browser page",
        handler=_tool_browser_snapshot,
    ))
    register(Skill(
        name="browser_click",
        category="web",
        description="Click an element by CSS/Playwright selector in the headless browser.",
        parameters={"selector": "CSS or Playwright selector"},
        status_prefix="Clicking element",
        handler=_tool_browser_click,
    ))
    register(Skill(
        name="browser_type",
        category="web",
        description="Type text into an input element in the headless browser.",
        parameters={"selector": "CSS or Playwright selector", "text": "Text to fill", "submit": "Press Enter if true"},
        status_prefix="Typing in browser",
        handler=_tool_browser_type,
    ))
    register(Skill(
        name="browser_screenshot",
        category="web",
        description="Take a screenshot of the current headless browser page and return an inline image URL.",
        parameters={"full_page": "Capture full scrollable page if true"},
        status_prefix="Taking screenshot",
        handler=_tool_browser_screenshot,
    ))
