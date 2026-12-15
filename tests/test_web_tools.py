from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import config  # noqa: E402
from app.agent import web  # noqa: E402
from app.agent.turn_context import TurnContext, bind_turn_context  # noqa: E402


class WebToolsTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    def test_search_provider_auto_resolution(self):
        for k in ("web_search_provider", "tavily_api_key", "brave_search_api_key", "searxng_base_url"):
            config._runtime_overrides[k] = ""
        self.assertEqual(web.resolve_search_provider(), "duckduckgo")

        config._runtime_overrides["searxng_base_url"] = "http://searxng:8080"
        self.assertEqual(web.resolve_search_provider(), "searxng")

        config._runtime_overrides["brave_search_api_key"] = "brave-key"
        self.assertEqual(web.resolve_search_provider(), "brave")

        config._runtime_overrides["tavily_api_key"] = "tavily-key"
        self.assertEqual(web.resolve_search_provider(), "tavily")

        config._runtime_overrides["web_search_provider"] = "duckduckgo"
        self.assertEqual(web.resolve_search_provider(), "duckduckgo")

    async def test_web_search_provider_dispatch_and_fallback(self):
        config._runtime_overrides["web_search_provider"] = "tavily"
        config._runtime_overrides["tavily_api_key"] = "tv-key"
        with patch.object(
            web,
            "_search_tavily",
            AsyncMock(return_value=[{"title": "T1", "href": "https://example.com", "body": "Body"}]),
        ):
            out = await web.web_search({"query": "python 3.13"})
        self.assertIn("T1", out)
        self.assertIn("https://example.com", out)

        # Fallback to DDG when Tavily raises
        with (
            patch.object(web, "_search_tavily", AsyncMock(side_effect=RuntimeError("429"))),
            patch.object(
                web,
                "_run_ddg_search",
                return_value=([{"title": "DDG1", "href": "https://ddg.example", "body": "ok"}], "auto"),
            ),
        ):
            out2 = await web.web_search({"query": "python 3.13"})
        self.assertIn("DDG1", out2)

    async def test_web_fetch_rejects_ssrf_redirect(self):
        redirect_resp = MagicMock()
        redirect_resp.status_code = 302
        redirect_resp.headers = {"location": "http://169.254.169.254/latest/meta-data/"}

        fake_client = MagicMock()
        fake_client.get = AsyncMock(return_value=redirect_resp)
        fake_client.__aenter__ = AsyncMock(return_value=fake_client)
        fake_client.__aexit__ = AsyncMock(return_value=False)

        async def fake_validate(url: str):
            if "169.254.169.254" in url or "127.0.0.1" in url:
                return f"Error: fetching non-public addresses is not allowed ({url})"
            return None

        with (
            patch.object(web.httpx, "AsyncClient", return_value=fake_client),
            patch.object(web, "validate_public_url", side_effect=fake_validate),
        ):
            res = await web.web_fetch({"url": "https://public.example.com/redir"})
        self.assertIn("non-public addresses is not allowed", res)

    def test_html_to_markdown_preserves_headings_links_and_strips_scripts(self):
        html = """
        <html><head><title>Doc</title><style>.x{color:red}</style></head>
        <body>
          <script>alert('xss')</script>
          <h1>Welcome</h1>
          <p>Read the <a href="/guide">Guide</a> now.</p>
          <ul><li>Item one</li><li>Item two</li></ul>
        </body></html>
        """
        md, links = web.html_to_markdown(html, base_url="https://docs.example.com")
        self.assertIn("Welcome", md)
        self.assertIn("Guide", md)
        self.assertIn("https://docs.example.com/guide", md)
        self.assertNotIn("alert('xss')", md)
        self.assertNotIn(".x{color:red}", md)
        self.assertTrue(any(href == "https://docs.example.com/guide" for _, href in links))

    async def test_open_url_validation_and_ws_event(self):
        self.assertIn("Error", await web.open_url({}))
        self.assertIn("Error", await web.open_url({"url": "file:///etc/passwd"}))
        self.assertIn("Error", await web.open_url({"url": "javascript:alert(1)"}))

        emitted: list[dict] = []

        async def sink(event: dict) -> None:
            emitted.append(event)

        with bind_turn_context(TurnContext(session_id="s-open", emit=sink)):
            res = await web.open_url({"url": "https://example.com/docs", "title": "Docs"})

        self.assertIn("https://example.com/docs", res)
        self.assertEqual(len(emitted), 1)
        self.assertEqual(emitted[0]["type"], "open_url")
        self.assertEqual(emitted[0]["url"], "https://example.com/docs")
        self.assertEqual(emitted[0]["session_id"], "s-open")

    async def test_playwright_ssrf_route_interceptor_blocks_private_targets(self):
        from app.agent import browser

        blocked_route = MagicMock()
        blocked_route.request = MagicMock(url="http://169.254.169.254/latest/meta-data/")
        blocked_route.abort = AsyncMock()
        blocked_route.continue_ = AsyncMock()

        await browser._ssrf_route_handler(blocked_route)
        blocked_route.abort.assert_awaited_once_with("blockedbyclient")
        blocked_route.continue_.assert_not_awaited()

        public_route = MagicMock()
        public_route.request = MagicMock(url="https://example.com/")
        public_route.abort = AsyncMock()
        public_route.continue_ = AsyncMock()

        with patch.object(browser, "validate_public_url", AsyncMock(return_value=None)):
            await browser._ssrf_route_handler(public_route)
        public_route.continue_.assert_awaited_once()
        public_route.abort.assert_not_awaited()


if __name__ == "__main__":
    unittest.main()
