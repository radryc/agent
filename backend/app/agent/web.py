"""Web search, rich markdown web_fetch (with redirect SSRF protection), and open_url."""

from __future__ import annotations

import asyncio
import html as html_lib
import ipaddress
import json
import logging
import re
import socket
import time
from html.parser import HTMLParser
from urllib.parse import urljoin, urlparse

import httpx
from duckduckgo_search import DDGS

from app.agent.turn_context import emit_turn_event, mark_untrusted_web_seen
from app.config import get_runtime

logger = logging.getLogger(__name__)

_DDG_BACKENDS = ("auto", "lite", "html")
_DDG_MAX_RESULTS = 10
_DDG_ATTEMPTS_PER_BACKEND = 2
_DDG_RETRY_BASE_SECONDS = 1.0
_MAX_REDIRECTS = 5
_MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024  # 2 MB cap before parsing

_SCRIPT_STYLE_RE = re.compile(r"<(script|style|noscript)[^>]*>.*?</\1>", re.IGNORECASE | re.DOTALL)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")
_BLANK_LINES_RE = re.compile(r"\n{3,}")


# ---------------------------------------------------------------------------
# SSRF-safe URL validation
# ---------------------------------------------------------------------------


async def validate_public_url(url: str) -> str | None:
    """Validate that url is http(s) and resolves only to public IP addresses."""
    try:
        parsed = urlparse(url)
    except Exception:
        return "Error: invalid url"
    if parsed.scheme not in {"http", "https"}:
        return "Error: url must start with http:// or https://"
    if not parsed.hostname:
        return "Error: url must include a hostname"
    hostname = parsed.hostname.strip().lower()
    if hostname in {"localhost", "localhost.localdomain"} or hostname.endswith(".localhost"):
        return "Error: local addresses are not allowed"
    try:
        ip = ipaddress.ip_address(hostname)
        addresses = [ip]
    except ValueError:
        try:
            loop = asyncio.get_running_loop()
            infos = await loop.getaddrinfo(
                hostname,
                parsed.port or (443 if parsed.scheme == "https" else 80),
                type=socket.SOCK_STREAM,
            )
        except socket.gaierror:
            return "Error: could not resolve hostname"
        except Exception as exc:
            return f"Error: hostname resolution failed: {exc}"
        addresses = []
        for info in infos:
            sockaddr = info[4]
            if sockaddr:
                try:
                    addresses.append(ipaddress.ip_address(sockaddr[0]))
                except ValueError:
                    continue
        if not addresses:
            return "Error: could not resolve hostname"
    for ip in addresses:
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_reserved
            or ip.is_multicast
            or ip.is_unspecified
        ):
            return f"Error: fetching non-public addresses is not allowed ({ip})"
    return None


# ---------------------------------------------------------------------------
# HTML -> Markdown / Text / Links extraction
# ---------------------------------------------------------------------------


def extract_title(html_text: str) -> str:
    match = re.search(r"<title[^>]*>(.*?)</title>", html_text, re.IGNORECASE | re.DOTALL)
    if not match:
        return ""
    title = _TAG_RE.sub(" ", match.group(1))
    return _WS_RE.sub(" ", html_lib.unescape(title)).strip()


def html_to_text(html_text: str) -> str:
    text = _SCRIPT_STYLE_RE.sub(" ", html_text)
    text = _TAG_RE.sub(" ", text)
    text = html_lib.unescape(text).replace("\xa0", " ")
    return _WS_RE.sub(" ", text).strip()


class _MarkdownHTMLParser(HTMLParser):
    """Dependency-free HTML -> Markdown converter preserving headings, links, lists, and code."""

    def __init__(self, base_url: str = "") -> None:
        super().__init__(convert_charrefs=True)
        self.base_url = base_url
        self._skip_depth = 0
        self._in_pre = False
        self._in_code = False
        self._link_href: str | None = None
        self._link_text: list[str] = []
        self._parts: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = dict(attrs)
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6"}:
            level = int(tag[1])
            self._parts.append(f"\n\n{'#' * level} ")
        elif tag in {"p", "div", "section", "article", "header", "footer", "blockquote", "tr"}:
            self._parts.append("\n\n")
        elif tag == "br":
            self._parts.append("\n")
        elif tag == "li":
            self._parts.append("\n- ")
        elif tag == "pre":
            self._in_pre = True
            self._parts.append("\n```\n")
        elif tag == "code" and not self._in_pre:
            self._in_code = True
            self._parts.append("`")
        elif tag == "a":
            href = (attr_map.get("href") or "").strip()
            if href and not href.startswith(("#", "javascript:", "mailto:")):
                self._link_href = urljoin(self.base_url, href) if self.base_url else href
                self._link_text = []

    def handle_endtag(self, tag: str) -> None:
        tag = tag.lower()
        if tag in {"script", "style", "noscript", "svg", "template"}:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return
        if tag in {"h1", "h2", "h3", "h4", "h5", "h6", "p", "blockquote"}:
            self._parts.append("\n\n")
        elif tag == "pre":
            self._in_pre = False
            self._parts.append("\n```\n")
        elif tag == "code" and self._in_code:
            self._in_code = False
            self._parts.append("`")
        elif tag == "a" and self._link_href is not None:
            label = _WS_RE.sub(" ", "".join(self._link_text)).strip()
            href = self._link_href
            self._link_href = None
            self._link_text = []
            if label:
                self.links.append((label, href))
                self._parts.append(f"[{label}]({href})")
            else:
                self._parts.append(href)

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0:
            return
        if self._link_href is not None:
            self._link_text.append(data)
            return
        if self._in_pre:
            self._parts.append(data)
        else:
            cleaned = _WS_RE.sub(" ", data)
            if cleaned.strip() or (self._parts and not self._parts[-1].endswith((" ", "\n"))):
                self._parts.append(cleaned)

    def render(self) -> str:
        raw = "".join(self._parts)
        lines = [line.rstrip() for line in raw.splitlines()]
        joined = "\n".join(lines).strip()
        return _BLANK_LINES_RE.sub("\n\n", joined)


def html_to_markdown(html_text: str, base_url: str = "") -> tuple[str, list[tuple[str, str]]]:
    """Convert HTML to Markdown, preferring trafilatura if installed, else built-in parser."""
    parser = _MarkdownHTMLParser(base_url=base_url)
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    links = parser.links
    try:
        import trafilatura  # type: ignore

        extracted = trafilatura.extract(
            html_text,
            output_format="markdown",
            include_links=True,
            include_tables=True,
            url=base_url or None,
        )
        if extracted and extracted.strip():
            return extracted.strip(), links
    except Exception:
        pass
    md = parser.render()
    return (md or html_to_text(html_text)), links


# ---------------------------------------------------------------------------
# Multi-provider web_search
# ---------------------------------------------------------------------------


def _is_ddg_rate_limited(exc: Exception) -> bool:
    text = str(exc).lower()
    return any(token in text for token in ("ratelimit", "rate limit", "429", "too many requests"))


def _run_ddg_search(query: str, max_results: int) -> tuple[list[dict], str] | tuple[None, str]:
    failures: list[str] = []
    saw_rate_limit = False
    for backend in _DDG_BACKENDS:
        for attempt in range(1, _DDG_ATTEMPTS_PER_BACKEND + 1):
            try:
                with DDGS() as ddgs:
                    results = list(ddgs.text(query, max_results=max_results, backend=backend))
                return results, backend
            except Exception as exc:
                failures.append(f"{backend}#{attempt}: {exc}")
                if _is_ddg_rate_limited(exc):
                    saw_rate_limit = True
                    if attempt < _DDG_ATTEMPTS_PER_BACKEND:
                        time.sleep(_DDG_RETRY_BASE_SECONDS * attempt)
                else:
                    break
    if saw_rate_limit:
        return None, (
            "Search temporarily unavailable due to provider rate limiting. "
            "Do not retry web_search immediately. Ask the user for a specific URL and use web_fetch instead."
        )
    if failures:
        return None, f"Search failed across backends: {' | '.join(failures[:3])}"
    return None, "Search failed: unknown error"


async def _search_tavily(
    query: str, max_results: int, *, topic: str = "general", time_range: str = ""
) -> list[dict]:
    api_key = str(get_runtime("tavily_api_key") or "").strip()
    if not api_key:
        raise ValueError("tavily_api_key is not configured")
    payload: dict = {
        "api_key": api_key,
        "query": query,
        "max_results": max_results,
        "topic": topic if topic in {"general", "news"} else "general",
    }
    if time_range in {"day", "week", "month", "year"}:
        payload["time_range"] = time_range
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        resp = await client.post("https://api.tavily.com/search", json=payload)
        resp.raise_for_status()
        data = resp.json()
    out: list[dict] = []
    for item in data.get("results") or []:
        out.append({
            "title": str(item.get("title") or ""),
            "href": str(item.get("url") or ""),
            "body": str(item.get("content") or ""),
        })
    return out


async def _search_brave(
    query: str, max_results: int, *, topic: str = "general", time_range: str = ""
) -> list[dict]:
    api_key = str(get_runtime("brave_search_api_key") or "").strip()
    if not api_key:
        raise ValueError("brave_search_api_key is not configured")
    params: dict = {"q": query, "count": max_results}
    freshness_map = {"day": "pd", "week": "pw", "month": "pm", "year": "py"}
    if time_range in freshness_map:
        params["freshness"] = freshness_map[time_range]
    endpoint = (
        "https://api.search.brave.com/res/v1/news/search"
        if topic == "news"
        else "https://api.search.brave.com/res/v1/web/search"
    )
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        resp = await client.get(
            endpoint,
            params=params,
            headers={
                "Accept": "application/json",
                "X-Subscription-Token": api_key,
            },
        )
        resp.raise_for_status()
        data = resp.json()
    raw_items = (
        (data.get("results") if topic == "news" else (data.get("web") or {}).get("results"))
        or []
    )
    out: list[dict] = []
    for item in raw_items[:max_results]:
        out.append({
            "title": str(item.get("title") or ""),
            "href": str(item.get("url") or ""),
            "body": str(item.get("description") or ""),
        })
    return out


async def _search_searxng(
    query: str, max_results: int, *, topic: str = "general", time_range: str = ""
) -> list[dict]:
    base_url = str(get_runtime("searxng_base_url") or "").strip().rstrip("/")
    if not base_url:
        raise ValueError("searxng_base_url is not configured")
    params: dict = {"q": query, "format": "json"}
    if topic == "news":
        params["categories"] = "news"
    if time_range in {"day", "week", "month", "year"}:
        params["time_range"] = time_range
    async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
        resp = await client.get(f"{base_url}/search", params=params)
        resp.raise_for_status()
        data = resp.json()
    out: list[dict] = []
    for item in (data.get("results") or [])[:max_results]:
        out.append({
            "title": str(item.get("title") or ""),
            "href": str(item.get("url") or ""),
            "body": str(item.get("content") or ""),
        })
    return out


def resolve_search_provider() -> str:
    """Resolve the active search provider from settings."""
    configured = str(get_runtime("web_search_provider") or "auto").strip().lower()
    if configured in {"tavily", "brave", "searxng", "duckduckgo"}:
        return configured
    if str(get_runtime("tavily_api_key") or "").strip():
        return "tavily"
    if str(get_runtime("brave_search_api_key") or "").strip():
        return "brave"
    if str(get_runtime("searxng_base_url") or "").strip():
        return "searxng"
    return "duckduckgo"


def _format_results(results: list[dict]) -> str:
    if not results:
        return "No results found."
    lines = []
    for i, r in enumerate(results, 1):
        lines.append(f"{i}. {r.get('title', '')}\n   {r.get('href', '')}\n   {r.get('body', '')}")
    return "\n\n".join(lines)


async def web_search(args: dict, *, ddg_runner=None) -> str:
    query = str(args.get("query", "")).strip()
    if not query:
        return "Error: no query provided"
    try:
        max_results = int(args.get("max_results", 5))
    except (TypeError, ValueError):
        return "Error: max_results must be an integer"
    max_results = max(1, min(max_results, _DDG_MAX_RESULTS))
    topic = str(args.get("topic", "general") or "general").strip().lower()
    time_range = str(args.get("time_range", "") or "").strip().lower()

    provider = resolve_search_provider()
    mark_untrusted_web_seen()

    if provider == "tavily":
        try:
            results = await _search_tavily(query, max_results, topic=topic, time_range=time_range)
            return _format_results(results)
        except Exception as exc:
            logger.warning("Tavily web_search failed, falling back to DuckDuckGo: %s", exc)
    elif provider == "brave":
        try:
            results = await _search_brave(query, max_results, topic=topic, time_range=time_range)
            return _format_results(results)
        except Exception as exc:
            logger.warning("Brave web_search failed, falling back to DuckDuckGo: %s", exc)
    elif provider == "searxng":
        try:
            results = await _search_searxng(query, max_results, topic=topic, time_range=time_range)
            return _format_results(results)
        except Exception as exc:
            logger.warning("SearXNG web_search failed, falling back to DuckDuckGo: %s", exc)

    try:
        runner = ddg_runner or _run_ddg_search
        results, detail = await asyncio.to_thread(runner, query, max_results)
        if results is None:
            logger.warning("web_search failed: %s", detail)
            return detail
        return _format_results(results)
    except Exception as exc:
        logger.warning("web_search failed: %s", exc)
        return f"Search failed: {exc}"


# ---------------------------------------------------------------------------
# SSRF-safe redirect-following web_fetch
# ---------------------------------------------------------------------------


async def _fetch_with_safe_redirects(
    url: str,
    *,
    headers: dict[str, str],
    client: httpx.AsyncClient,
    url_validator=None,
) -> tuple[httpx.Response | None, str, str | None]:
    """Fetch url, re-validating every redirect hop against validate_public_url."""
    validator = url_validator or validate_public_url
    current_url = url
    for _ in range(_MAX_REDIRECTS + 1):
        validation_error = await validator(current_url)
        if validation_error:
            return None, current_url, validation_error
        resp = await client.get(current_url, headers=headers, follow_redirects=False)
        if resp.status_code in {301, 302, 303, 307, 308}:
            location = resp.headers.get("location")
            if not location:
                return resp, current_url, None
            current_url = urljoin(current_url, location)
            continue
        return resp, current_url, None
    return None, current_url, f"Error: too many redirects (>{_MAX_REDIRECTS})"


async def web_fetch(args: dict, *, url_validator=None, http_client_cls=None) -> str:
    url = str(args.get("url", "")).strip()
    if not url:
        return "Error: no url provided"
    try:
        max_chars = int(args.get("max_chars", 12000))
    except (TypeError, ValueError):
        return "Error: max_chars must be an integer"
    max_chars = max(500, min(max_chars, 30000))
    mode = str(args.get("mode", "markdown") or "markdown").strip().lower()
    if mode not in {"markdown", "text", "links"}:
        mode = "markdown"

    headers = {
        "User-Agent": "StrataAssistant/1.0 (+local web_fetch tool)",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,application/json;q=0.8,*/*;q=0.7",
    }

    client_cls = http_client_cls or httpx.AsyncClient
    try:
        async with client_cls(timeout=httpx.Timeout(30.0, connect=10.0)) as client:
            resp, final_url, err = await _fetch_with_safe_redirects(
                url, headers=headers, client=client, url_validator=url_validator
            )
            if err:
                return err
            assert resp is not None
            resp.raise_for_status()
            content_type = (resp.headers.get("content-type") or "").lower()
            raw_content = getattr(resp, "content", None)
            if isinstance(raw_content, (bytes, bytearray)):
                raw_bytes = bytes(raw_content[:_MAX_DOWNLOAD_BYTES])
                body = raw_bytes.decode(getattr(resp, "encoding", None) or "utf-8", errors="replace")
            else:
                body = str(getattr(resp, "text", "") or "")[:_MAX_DOWNLOAD_BYTES]
                raw_bytes = body.encode("utf-8", errors="replace")
    except Exception as exc:
        logger.warning("web_fetch failed for %s: %s", url, exc)
        return f"Fetch failed: {exc}"

    mark_untrusted_web_seen()

    if "application/json" in content_type:
        try:
            text = json.dumps(json.loads(body), indent=2)
        except Exception:
            text = body.strip()
        title = ""
    elif "application/pdf" in content_type:
        title = ""
        try:
            import io
            from pypdf import PdfReader  # type: ignore

            reader = PdfReader(io.BytesIO(raw_bytes))
            text = "\n\n".join((page.extract_text() or "") for page in reader.pages).strip()
        except Exception:
            text = "PDF content fetched, but pypdf is not installed to extract text."
    elif "html" in content_type or "<html" in body[:500].lower():
        title = extract_title(body)
        if mode == "text":
            text = html_to_text(body)
        elif mode == "links":
            _, links = html_to_markdown(body, base_url=final_url)
            if not links:
                text = "No links found."
            else:
                text = "\n".join(f"- [{label}]({href})" for label, href in links[:100])
        else:
            text, _ = html_to_markdown(body, base_url=final_url)
    else:
        title = ""
        text = body.strip()

    if not text:
        reader_prefix = str(get_runtime("web_reader_prefix") or "").strip()
        if reader_prefix:
            try:
                reader_url = f"{reader_prefix.rstrip('/')}/{final_url}"
                async with httpx.AsyncClient(timeout=httpx.Timeout(20.0)) as client:
                    r_resp = await client.get(reader_url, headers=headers)
                    r_resp.raise_for_status()
                    text = r_resp.text.strip()
            except Exception as exc:
                logger.debug("web_reader_prefix fallback failed: %s", exc)
    if not text:
        return f"Fetched {final_url} but no readable text content was extracted."

    clipped = text[:max_chars]
    title_line = f"Title: {title}\n" if title else ""
    suffix = "\n...[truncated]" if len(text) > len(clipped) else ""
    return f"URL: {final_url}\n{title_line}Content:\n{clipped}{suffix}"


# ---------------------------------------------------------------------------
# open_url UI/CLI action
# ---------------------------------------------------------------------------


async def open_url(args: dict) -> str:
    url = str(args.get("url", "")).strip()
    title = str(args.get("title", "") or "").strip()
    if not url:
        return "Error: no url provided"
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        return "Error: url must be a valid http:// or https:// URL"
    emitted = await emit_turn_event({
        "type": "open_url",
        "url": url,
        "title": title or parsed.hostname,
    })
    label = f" ({title})" if title else ""
    if emitted:
        return f"Opened link card for {url}{label}."
    return f"Link ready: {url}{label}"
