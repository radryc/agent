"""Tier A coverage for app.agent.tools.

Every network/subprocess/SDK boundary is mocked; no external calls are made.
"""

import asyncio
import base64
import json
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import tools as T  # noqa: E402
from app.agent import workspace as W  # noqa: E402
from app.agent import steve_draft  # noqa: E402
from app.config import settings  # noqa: E402


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeResponse:
    def __init__(self, status_code=200, text="", json_data=None, headers=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.headers = headers or {}

    @property
    def is_error(self):
        return self.status_code >= 400

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("GET", "http://test")
            raise httpx.HTTPStatusError(
                "boom",
                request=request,
                response=httpx.Response(self.status_code, request=request),
            )


class FakeAsyncClient:
    def __init__(self, responses=None, exc=None, calls=None):
        self.responses = list(responses or [])
        self.exc = exc
        self.calls = calls if calls is not None else []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get(self, url, **_kwargs):
        self.calls.append(("GET", url))
        if self.exc:
            raise self.exc
        return self.responses.pop(0)

    async def post(self, url, **_kwargs):
        self.calls.append(("POST", url))
        if self.exc:
            raise self.exc
        return self.responses.pop(0)


def _client_factory(client):
    def _factory(*_args, **_kwargs):
        return client

    return _factory


# ---------------------------------------------------------------------------
# Sync helper coverage
# ---------------------------------------------------------------------------

class SyncHelpersTest(unittest.TestCase):
    def test_truncate(self):
        self.assertEqual(T._truncate("abc", 10), "abc")
        out = T._truncate("abcdefghij", 4)
        self.assertTrue(out.startswith("abcd"))
        self.assertIn("truncated", out)

    def test_bool_and_int(self):
        self.assertTrue(T._to_bool(True))
        self.assertFalse(T._to_bool(False))
        self.assertTrue(T._to_bool(None, default=True))
        for value in ("1", "true", "YES", "y", "on"):
            self.assertTrue(T._to_bool(value))
        self.assertFalse(T._to_bool("nope"))
        self.assertEqual(T._to_int("5", 1, 0, 10), 5)
        self.assertEqual(T._to_int("bad", 3, 0, 10), 3)
        self.assertEqual(T._to_int(100, 3, 0, 10), 10)
        self.assertEqual(T._to_int(-1, 3, 0, 10), 0)

    def test_is_mutation_confirmed(self):
        self.assertTrue(T._is_mutation_confirmed({"confirm": True}))
        self.assertTrue(T._is_mutation_confirmed({"confirm": "CONFIRM"}))
        self.assertTrue(T._is_mutation_confirmed({"confirm": "approved"}))
        self.assertFalse(T._is_mutation_confirmed({}))

    def test_deep_get(self):
        data = {"a": None, "b": 0, "c": {"nested": 1}, "d": "value"}
        self.assertEqual(T._deep_get(data, "a", "b"), "0")
        self.assertEqual(T._deep_get(data, "c", "d"), "value")
        self.assertEqual(T._deep_get(data, "missing"), "")

    def test_extract_event_list(self):
        self.assertEqual(T._extract_event_list("x"), [])
        self.assertEqual(
            T._extract_event_list([{"a": 1}, "x"]), [{"a": 1}]
        )
        nested = {"outer": {"events": [{"a": 1}, {"b": 2}], "other": [{"c": 3}]}}
        self.assertEqual(len(T._extract_event_list(nested)), 2)
        self.assertEqual(T._extract_event_list({"x": 1}), [])

    def test_classify_event(self):
        self.assertEqual(T._classify_event("ERROR failed"), "failure")
        self.assertEqual(T._classify_event("reconcile success"), "success")
        self.assertEqual(T._classify_event("nothing"), "unknown")

    def test_summarize_events_empty(self):
        self.assertIn("No Guardian events", T._summarize_guardian_events([]))

    def test_summarize_events_full(self):
        events = [
            {
                "partition": "monofs",
                "timestamp": "2026-01-01T00:00:00Z",
                "level": "ERROR",
                "message": "metadata not found",
                "intent": "router",
            },
            {
                "metadata": {
                    "partitionName": "doctor",
                    "reason": "reconcile success",
                },
                "time": "2025-12-31T00:00:00Z",
                "severity": "info",
            },
            {"partition": "unknown", "message": "started"},
        ]
        text = T._summarize_guardian_events(events, requested_partition="monofs")
        self.assertIn("Analyzed 3 Guardian events", text)
        self.assertIn("failure=1", text)
        self.assertIn("Partition breakdown", text)
        self.assertIn("Recent failure signals", text)
        self.assertIn("monofs", text)

    def test_summarize_events_no_failures(self):
        text = T._summarize_guardian_events(
            [{"partition": "monofs", "level": "success", "message": "ok"}]
        )
        self.assertIn("No failure events found", text)
        self.assertIn("Recommended next steps", text)

    def test_guardianctl_bin_variants(self):
        with patch.dict("os.environ", {}, clear=True), patch.object(
            T.shutil, "which", return_value=None
        ), patch.object(T.os.path, "isfile", return_value=False):
            self.assertIsNone(T._guardianctl_bin())

        with patch.dict("os.environ", {"GUARDIANCTL_BIN": "customctl"}, clear=True), patch.object(
            T.shutil, "which", return_value="/usr/bin/customctl"
        ):
            self.assertEqual(T._guardianctl_bin(), "/usr/bin/customctl")

        with patch.dict("os.environ", {"GUARDIANCTL_BIN": "/opt/gctl"}, clear=True), patch.object(
            T.os.path, "isfile", return_value=True
        ), patch.object(T.os, "access", return_value=True):
            self.assertEqual(T._guardianctl_bin(), "/opt/gctl")

        with patch.dict("os.environ", {"GUARDIANCTL_BIN": "/opt/missing"}, clear=True), patch.object(
            T.os.path, "isfile", return_value=False
        ):
            # Falls through to the remaining candidates.
            with patch.object(T.shutil, "which", return_value=None), patch.object(
                T.os.path, "isfile", return_value=False
            ):
                self.assertIsNone(T._guardianctl_bin())

    def test_guardianctl_base_command(self):
        with patch.object(T, "_guardianctl_bin", return_value=None):
            self.assertIsNone(T._guardianctl_base_command())

        with patch.object(T, "_guardianctl_bin", return_value="/bin/g"), patch.object(
            T, "get_runtime", return_value="router:1"
        ), patch.dict("os.environ", {}, clear=True):
            self.assertEqual(
                T._guardianctl_base_command(),
                ["/bin/g", "-format", "json", "-monofs-router", "router:1"],
            )

        with patch.object(T, "_guardianctl_bin", return_value="/bin/g"), patch.object(
            T, "get_runtime", return_value=""
        ), patch.dict(
            "os.environ", {"GUARDIAN_DISCOVERY_TOKEN": "tok"}, clear=True
        ), patch.object(settings, "guardian_url", "http://guardian"), patch.dict(
            "os.environ", {"MONOFS_ROUTER": ""}, clear=False
        ):
            cmd = T._guardianctl_base_command()
        self.assertEqual(
            cmd,
            [
                "/bin/g",
                "-format",
                "json",
                "-guardian-url",
                "http://guardian",
                "-guardian-discovery-token",
                "tok",
            ],
        )

    def test_guardianctl_base_command_without_guardian_url(self):
        with patch.object(T, "_guardianctl_bin", return_value="/bin/g"), patch.object(
            T, "get_runtime", return_value=""
        ), patch.dict("os.environ", {}, clear=True), patch.object(
            settings, "guardian_url", ""
        ):
            self.assertEqual(T._guardianctl_base_command(), ["/bin/g", "-format", "json"])

    def test_html_and_title(self):
        html = (
            "<html><head><title>A &amp; B</title></head>"
            "<body><style>x{}</style><script>y()</script><p>Hello&nbsp;world</p></body></html>"
        )
        self.assertEqual(T._html_to_text(html), "A &amp; B Hello world")
        self.assertEqual(T._extract_title(html), "A &amp; B")
        self.assertEqual(T._extract_title("<html></html>"), "")

    def test_ddg_rate_limited(self):
        self.assertTrue(T._is_ddg_rate_limited(Exception("HTTP 429 too many requests")))
        self.assertTrue(T._is_ddg_rate_limited(Exception("Ratelimit hit")))
        self.assertFalse(T._is_ddg_rate_limited(Exception("boom")))

    def test_run_ddg_search_success(self):
        class FakeDDGS:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def text(self, query, max_results, backend):
                return [{"title": "T", "href": "http://x", "body": "B"}]

        with patch.object(T, "DDGS", FakeDDGS):
            results, backend = T._run_ddg_search("q", 3)
        self.assertEqual(results[0]["title"], "T")
        self.assertEqual(backend, "auto")

    def test_run_ddg_search_rate_limited(self):
        class FakeDDGS:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def text(self, *_args, **_kwargs):
                raise RuntimeError("429 too many requests")

        with patch.object(T, "DDGS", FakeDDGS), patch.object(T.time, "sleep") as sleep:
            results, detail = T._run_ddg_search("q", 3)
        self.assertIsNone(results)
        self.assertIn("rate limiting", detail)
        self.assertTrue(sleep.called)

    def test_run_ddg_search_failure(self):
        class FakeDDGS:
            def __enter__(self):
                return self

            def __exit__(self, *_exc):
                return False

            def text(self, *_args, **_kwargs):
                raise RuntimeError("network down")

        with patch.object(T, "DDGS", FakeDDGS):
            results, detail = T._run_ddg_search("q", 3)
        self.assertIsNone(results)
        self.assertIn("Search failed across backends", detail)

    def test_log_helpers(self):
        record = {
            "partition": "monofs",
            "service": "monofs.router-a",
            "attributes": {
                "guardian.partition": "monofs",
                "guardian.component": "monofs-router",
                "guardian.asset": "router-a",
                "service.alias": "alias",
            },
        }
        self.assertEqual(T._log_record_partition(record), "monofs")
        self.assertEqual(T._log_record_partition({"attributes": {}}), "")
        self.assertTrue(T._log_record_matches(record, service="router", component="monofs-router", asset="router-a"))
        self.assertFalse(T._log_record_matches(record, component="other"))
        self.assertFalse(T._log_record_matches(record, asset="other"))
        self.assertFalse(T._log_record_matches(record, service="nope"))
        self.assertTrue(T._record_matches_partition({"resource_attributes": {"guardian_partition": "monofs"}}, "monofs"))
        self.assertTrue(T._record_matches_partition({"service": "monofs.router"}, "monofs"))
        self.assertTrue(T._record_matches_partition({"service": "monofs-router"}, "monofs"))
        self.assertFalse(T._record_matches_partition({"service": "doctor.x"}, "monofs"))
        self.assertTrue(T._record_matches_partition({}, ""))

    def test_span_is_error(self):
        self.assertTrue(T._span_is_error({"status_code": "STATUS_CODE_ERROR"}))
        self.assertTrue(T._span_is_error({"attributes": {"http.status_code": "503"}}))
        self.assertFalse(T._span_is_error({"attributes": {"http.status_code": "bad"}}))
        self.assertFalse(T._span_is_error({}))

    def test_normalize_logql_severity(self):
        self.assertEqual(
            T._normalize_logql_severity('{level="warn"}'), '{level=~"(?i)warn"}'
        )

    def test_compact_loki_variants(self):
        self.assertEqual(T._compact_loki_payload("not json"), "not json")
        self.assertEqual(T._compact_loki_payload('{"data": 1}'), '{"data": 1}')
        matrix = json.dumps({"data": {"resultType": "matrix", "result": []}})
        self.assertIn("result_type", T._compact_loki_payload(matrix))
        streams = {
            "data": {
                "resultType": "streams",
                "result": [
                    "skip",
                    {"stream": {"a": "b"}, "values": [["1", "line"], "bad", ["2"]]},
                ],
            }
        }
        out = json.loads(T._compact_loki_payload(json.dumps(streams)))
        self.assertEqual(out["lines"], 1)
        out = json.loads(T._compact_loki_payload(json.dumps({"data": {"result": "x"}})))
        self.assertEqual(out["streams"], 0)

    def test_compact_tempo_variants(self):
        self.assertEqual(T._compact_tempo_search("not json"), "not json")
        self.assertEqual(T._compact_tempo_search("[1]"), "[1]")
        raw = json.dumps(
            {
                "traces": [
                    "skip",
                    {
                        "traceID": "a",
                        "spanSets": [{"matched": "2", "spans": [{"name": "x"}, {}]}],
                    },
                ]
            }
        )
        out = json.loads(T._compact_tempo_search(raw))
        self.assertEqual(out["traces"][0]["matched_spans"], 2)
        self.assertEqual(out["traces"][0]["span_names"], ["x"])

    def test_compact_traceql_metrics_variants(self):
        self.assertEqual(T._compact_traceql_metrics("bad"), "bad")
        self.assertEqual(T._compact_traceql_metrics('{"series": 1}'), '{"series": 1}')
        raw = json.dumps(
            {
                "series": [
                    "skip",
                    {
                        "labels": [{"key": "s", "value": "v"}, {"value": "x"}],
                        "samples": [],
                    },
                ]
            }
        )
        out = json.loads(T._compact_traceql_metrics(raw))
        self.assertEqual(out["results"][0]["labels"], {"s": "v"})
        self.assertIsNone(out["results"][0]["last"])

    def test_compact_metric_variants(self):
        self.assertEqual(T._compact_metric_payload("bad"), "bad")
        self.assertEqual(T._compact_metric_payload("{}"), "{}")
        self.assertEqual(T._compact_metric_payload('{"data": {}}'), '{"data": {}}')
        raw = json.dumps(
            {
                "data": {
                    "resultType": "matrix",
                    "result": [
                        "skip",
                        {
                            "metric": {"__name__": "m", "noise": "x", "other": ""},
                            "values": [[1, "2"], [2, "3"]],
                        },
                        {"metric": {"job": "j"}, "value": [1, "1"]},
                    ],
                }
            }
        )
        out = json.loads(T._compact_metric_payload(raw))
        self.assertEqual(out["results"][0]["labels"], {"__name__": "m"})
        self.assertEqual(out["results"][0]["points"], 2)
        self.assertEqual(out["results"][1]["value"], [1, "1"])

    def test_guardian_summary_helpers(self):
        payload = {
            "partition": {"manifest": {"metadata": {"name": "monofs"}}},
            "generatedAt": "now",
            "health": {"status": "healthy", "healthy": 3},
            "intents": [
                "skip",
                {
                    "name": "router",
                    "status": "ok",
                    "locked": False,
                    "taskActive": True,
                    "assets": [
                        "skip",
                        {
                            "name": "router-a",
                            "type": "Compute",
                            "status": "ready",
                            "ports": [80],
                            "replicas": 2,
                        },
                    ],
                },
            ],
        }
        self.assertEqual(T._guardian_partition_name(payload), "monofs")
        self.assertEqual(T._guardian_partition_name({}), "")
        self.assertEqual(T._guardian_intent_names(payload), ["router"])
        self.assertEqual(T._guardian_find_intent(payload, "router")["status"], "ok")
        self.assertIsNone(T._guardian_find_intent(payload, "missing"))
        summary = T._guardian_partition_summary(payload)
        self.assertEqual(summary["partition"], "monofs")
        self.assertEqual(summary["intents"][0]["assets"][0]["name"], "router-a")
        self.assertIsNone(T._guardian_partition_summary(payload, "missing"))
        self.assertEqual(T._guardian_partition_summary(payload, "router")["intents"][0]["name"], "router")

        manifest = {
            "spec": {
                "assets": [
                    {"name": "router-a", "x": 1},
                    {"name": "router-b"},
                ]
            }
        }
        filtered = T._guardian_filter_manifest(manifest, "router-a")
        self.assertEqual(len(filtered["spec"]["assets"]), 1)

        view = T._guardian_intent_manifest_view(payload, "router")
        self.assertEqual(view["intent"], "router")
        self.assertEqual(view["assets"][0]["name"], "router-a")
        self.assertIsNone(T._guardian_intent_manifest_view(payload, "missing"))
        filtered_view = T._guardian_intent_manifest_view(payload, "router", "missing")
        self.assertIsNone(filtered_view)
        self.assertEqual(
            T._guardian_asset_names(
                {"manifest": {"spec": {"assets": [{"name": "router-a"}, {}]}}}
            ),
            ["router-a"],
        )
        self.assertEqual(T._guardian_asset_names({}), [])
        self.assertEqual(T._drop_empty({"a": "", "b": [], "c": {}, "d": None, "e": 0}), {"e": 0})


# ---------------------------------------------------------------------------
# Async boundary helpers
# ---------------------------------------------------------------------------

class AsyncHelpersTest(unittest.IsolatedAsyncioTestCase):
    async def test_validate_public_url_rejections(self):
        self.assertEqual(await T._validate_public_url("ftp://example.com"), "Error: url must start with http:// or https://")
        self.assertEqual(await T._validate_public_url("http://"), "Error: url must include a hostname")
        self.assertEqual(await T._validate_public_url("http://localhost/x"), "Error: local addresses are not allowed")
        self.assertIn("non-public", await T._validate_public_url("http://127.0.0.1/x"))
        self.assertIn("non-public", await T._validate_public_url("http://10.0.0.5/x"))
        self.assertIsNone(await T._validate_public_url("http://93.184.216.34/x"))

    async def test_validate_public_url_dns(self):
        class Loop:
            def __init__(self, infos=None, exc=None):
                self.infos = infos or []
                self.exc = exc

            async def getaddrinfo(self, *_args, **_kwargs):
                if self.exc:
                    raise self.exc
                return self.infos

        import socket

        with patch("asyncio.get_running_loop", return_value=Loop(exc=socket.gaierror())):
            self.assertEqual(
                await T._validate_public_url("http://missing.example/x"),
                "Error: could not resolve hostname",
            )
        with patch("asyncio.get_running_loop", return_value=Loop(exc=RuntimeError("dns"))):
            self.assertIn(
                "hostname resolution failed",
                await T._validate_public_url("http://missing.example/x"),
            )
        infos = [(2, 1, 6, "", ("10.0.0.1", 80))]
        with patch("asyncio.get_running_loop", return_value=Loop(infos=infos)):
            self.assertIn(
                "non-public",
                await T._validate_public_url("http://internal.example/x"),
            )
        infos = [(2, 1, 6, "", ("93.184.216.34", 80)), (2, 1, 6, "", None)]
        with patch("asyncio.get_running_loop", return_value=Loop(infos=infos)):
            self.assertIsNone(await T._validate_public_url("http://public.example/x"))

    async def test_generate_image_variants(self):
        self.assertEqual(
            await T._generate_image_with_gemini({}), "Error: no prompt provided"
        )
        with patch("app.config.get_runtime", return_value=""):
            self.assertIn(
                "API key is not configured",
                await T._generate_image_with_gemini({"prompt": "x"}),
            )
        with patch("app.config.get_runtime", side_effect=lambda key: "key" if key == "gemini_api_key" else None):
            self.assertIn(
                "must be an integer",
                await T._generate_image_with_gemini(
                    {"prompt": "x", "number_of_images": "abc"}
                ),
            )
            self.assertIn(
                "between 1 and 4",
                await T._generate_image_with_gemini(
                    {"prompt": "x", "number_of_images": 9}
                ),
            )

        with patch("app.config.get_runtime", side_effect=lambda key: "key" if key == "gemini_api_key" else None), patch(
            "app.image.gemini_client.generate_images",
            AsyncMock(return_value=["http://img/1", "http://img/2"]),
        ):
            out = await T._generate_image_with_gemini({"prompt": "x", "number_of_images": 2})
        self.assertIn("![gemini generated image](http://img/1)", out)

        with patch("app.config.get_runtime", side_effect=lambda key: "key" if key == "gemini_api_key" else None), patch(
            "app.image.gemini_client.generate_images", AsyncMock(return_value=[])
        ):
            self.assertIn("no image URL", await T._generate_image_with_gemini({"prompt": "x"}))

        with patch("app.config.get_runtime", side_effect=lambda key: "key" if key == "gemini_api_key" else None), patch(
            "app.image.gemini_client.generate_images",
            AsyncMock(side_effect=RuntimeError("quota")),
        ):
            self.assertIn(
                "failed: quota", await T._generate_image_with_gemini({"prompt": "x"})
            )

    async def test_run_subprocess_success_and_error(self):
        out = await T._run_subprocess([sys.executable, "-c", "print('hello')"])
        self.assertEqual(out, "hello")
        err = await T._run_subprocess(
            [sys.executable, "-c", "import sys; sys.stderr.write('bad'); sys.exit(3)"]
        )
        self.assertIn("Error (exit 3)", err)
        self.assertIn("bad", err)
        empty = await T._run_subprocess([sys.executable, "-c", "pass"])
        self.assertEqual(empty, "(empty output)")

    async def test_run_subprocess_timeout(self):
        out = await T._run_subprocess(
            [sys.executable, "-c", "import time; time.sleep(5)"], timeout=0.2
        )
        self.assertIn("timed out", out)

    async def test_monofs_env(self):
        with patch.object(T.oidc, "get_token", AsyncMock(return_value="tok")):
            env = await T._monofs_env()
        self.assertEqual(env["MONOFS_TOKEN"], "tok")
        with patch.object(T.oidc, "get_token", AsyncMock(return_value="")):
            env = await T._monofs_env()
        self.assertNotIn("MONOFS_TOKEN", env)

    async def test_guardian_get_retries_m2m_candidate(self):
        client = FakeAsyncClient(
            [FakeResponse(404, text="missing"), FakeResponse(200, text="ok")]
        )
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertEqual(await T._guardian_get("/api/overview"), "ok")
        self.assertIn("/api/m2m/overview", client.calls[0][1])

    async def test_guardian_get_raises_last_error(self):
        client = FakeAsyncClient(exc=RuntimeError("down"))
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            with self.assertRaises(RuntimeError):
                await T._guardian_get("/api/overview")

    async def test_guardian_post(self):
        client = FakeAsyncClient([FakeResponse(200, text="posted")])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertEqual(await T._guardian_post("api/x"), "posted")
        client = FakeAsyncClient([FakeResponse(500, text="bad")])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            with self.assertRaises(Exception):
                await T._guardian_post("api/x")

    async def test_doctor_get_and_post_errors(self):
        response = FakeResponse(
            500,
            text=json.dumps({"cause": "backend_timeout", "requestId": "req-1"}),
        )
        client = FakeAsyncClient([response])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            with self.assertRaises(T.DoctorQueryError) as ctx:
                await T._doctor_get("/x")
        self.assertIn("cause=backend_timeout", str(ctx.exception))
        self.assertIn("request_id=req-1", str(ctx.exception))

        client = FakeAsyncClient([FakeResponse(200, text="ok")])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertEqual(await T._doctor_get("/x"), "ok")

        client = FakeAsyncClient([FakeResponse(500, text="oops")])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            with self.assertRaises(T.DoctorQueryError):
                await T._doctor_post("/x", {})
        client = FakeAsyncClient([FakeResponse(200, text="posted")])
        with patch.object(T.oidc, "auth_headers", AsyncMock(return_value={})), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertEqual(await T._doctor_post("/x", {}), "posted")

    async def test_doctor_error_detail_variants(self):
        long_body = "x" * 2500
        text = T._doctor_error_detail(
            FakeResponse(502, text=long_body, headers={"x-request-id": "abc"})
        )
        self.assertIn("HTTP 502", text)
        self.assertIn("request_id=abc", text)
        self.assertIn("truncated", text)
        plain = T._doctor_error_detail(FakeResponse(500, text="plain text"))
        self.assertIn("plain text", plain)
        empty = T._doctor_error_detail(FakeResponse(500, text=""))
        self.assertEqual(empty, "HTTP 500")


# ---------------------------------------------------------------------------
# Tool handler coverage
# ---------------------------------------------------------------------------

class ToolHandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_datetime_calculate_web_search_fetch(self):
        self.assertIn("T", await T._tool_datetime_now({}))
        self.assertEqual(await T._tool_calculate({"expression": "2+2"}), "4")
        self.assertEqual(
            await T._tool_calculate({}), "Error: no expression provided"
        )
        self.assertTrue(
            (await T._tool_calculate({"expression": "1/0"})).startswith("Error:")
        )

        self.assertEqual(await T._tool_web_search({}), "Error: no query provided")
        self.assertIn(
            "must be an integer",
            await T._tool_web_search({"query": "q", "max_results": "x"}),
        )
        with patch.object(
            T, "_run_ddg_search", return_value=([{"title": "T", "href": "h", "body": "b"}], "auto")
        ):
            out = await T._tool_web_search({"query": "q"})
        self.assertIn("1. T", out)
        with patch.object(T, "_run_ddg_search", return_value=([], "auto")):
            self.assertEqual(await T._tool_web_search({"query": "q"}), "No results found.")
        with patch.object(T, "_run_ddg_search", return_value=(None, "rate limited")):
            self.assertEqual(await T._tool_web_search({"query": "q"}), "rate limited")
        with patch.object(T, "_run_ddg_search", side_effect=RuntimeError("boom")):
            self.assertIn("Search failed: boom", await T._tool_web_search({"query": "q"}))

        self.assertEqual(await T._tool_web_fetch({}), "Error: no url provided")
        with patch.object(T, "_validate_public_url", AsyncMock(return_value="Error: blocked")):
            self.assertEqual(await T._tool_web_fetch({"url": "http://x"}), "Error: blocked")
        client = FakeAsyncClient(
            [FakeResponse(200, text="<html><title>T</title><body>Hi</body></html>", headers={"content-type": "text/html"})]
        )
        with patch.object(T, "_validate_public_url", AsyncMock(return_value=None)), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            out = await T._tool_web_fetch({"url": "http://x"})
        self.assertIn("Title: T", out)
        self.assertIn("Hi", out)
        with patch.object(T, "_validate_public_url", AsyncMock(return_value=None)):
            self.assertIn(
                "must be an integer",
                await T._tool_web_fetch({"url": "http://x", "max_chars": "x"}),
            )
        client = FakeAsyncClient([FakeResponse(200, text="   ", headers={"content-type": "text/plain"})])
        with patch.object(T, "_validate_public_url", AsyncMock(return_value=None)), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertIn("no readable text", await T._tool_web_fetch({"url": "http://x"}))
        client = FakeAsyncClient(exc=RuntimeError("bad"))
        with patch.object(T, "_validate_public_url", AsyncMock(return_value=None)), patch.object(
            T.httpx, "AsyncClient", _client_factory(client)
        ):
            self.assertIn("Fetch failed: bad", await T._tool_web_fetch({"url": "http://x"}))

    async def test_generate_image_tool(self):
        with patch.object(
            T, "_generate_image_with_gemini", AsyncMock(return_value="img")
        ):
            self.assertEqual(await T._tool_generate_image({"prompt": "x"}), "img")

    async def test_stack_check(self):
        with patch.object(T, "_guardian_get", AsyncMock(return_value="g")), patch.object(
            T, "_doctor_get", AsyncMock(return_value="d")
        ), patch.object(T, "_run_subprocess", AsyncMock(return_value="help")), patch.object(
            T, "_guardianctl_base_command", return_value=["gctl"]
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            out = json.loads(await T._tool_strata_stack_check({"timeout_seconds": 5}))
        self.assertEqual(out["checks"]["guardian_api"]["status"], "ok")
        self.assertEqual(out["checks"]["guardianctl"]["status"], "ok")

        with patch.object(T, "_guardian_get", AsyncMock(side_effect=RuntimeError("g"))), patch.object(
            T, "_doctor_get", AsyncMock(side_effect=RuntimeError("d"))
        ), patch.object(T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("m"))), patch.object(
            T, "_guardianctl_base_command", return_value=None
        ):
            out = json.loads(await T._tool_strata_stack_check({}))
        self.assertEqual(out["checks"]["guardian_api"]["status"], "error")
        self.assertEqual(out["checks"]["doctor_query"]["status"], "error")
        self.assertEqual(out["checks"]["monofs_session_cli"]["status"], "error")
        self.assertIn("not found", out["checks"]["guardianctl"]["details"])

        with patch.object(T, "_guardian_get", AsyncMock(return_value="g")), patch.object(
            T, "_doctor_get", AsyncMock(return_value="d")
        ), patch.object(T, "_run_subprocess", AsyncMock(return_value="Error: nope")), patch.object(
            T, "_guardianctl_base_command", return_value=["gctl"]
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            out = json.loads(await T._tool_strata_stack_check({}))
        self.assertEqual(out["checks"]["guardianctl"]["status"], "error")

        with patch.object(T, "_guardian_get", AsyncMock(return_value="g")), patch.object(
            T, "_doctor_get", AsyncMock(return_value="d")
        ), patch.object(T, "_run_subprocess", AsyncMock(side_effect=[RuntimeError("m"), RuntimeError("g")])), patch.object(
            T, "_guardianctl_base_command", return_value=["gctl"]
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            out = json.loads(await T._tool_strata_stack_check({}))
        self.assertEqual(out["checks"]["guardianctl"]["status"], "error")

    async def test_sso_status(self):
        with patch.object(T.oidc, "status", AsyncMock(return_value={"authenticated": True})):
            out = json.loads(await T._tool_agent_sso_status({}))
        self.assertTrue(out["authenticated"])

    async def test_lb_edge_services(self):
        client = FakeAsyncClient([FakeResponse(200, text="services")])
        with patch.object(T.httpx, "AsyncClient", _client_factory(client)):
            self.assertEqual(await T._tool_lb_edge_services({}), "services")
        client = FakeAsyncClient(exc=RuntimeError("down"))
        with patch.object(T.httpx, "AsyncClient", _client_factory(client)):
            self.assertIn("query failed: down", await T._tool_lb_edge_services({}))

    async def test_view_context(self):
        seen = []

        async def fake_execute(name, args, allowed=None):
            seen.append((name, args))
            return "result"

        with patch.object(T, "execute_tool", side_effect=fake_execute):
            out = await T._tool_strata_view_context({"product": "doctor", "path": "/logs"})
            self.assertIn("View: Doctor", out)
            self.assertEqual(seen[0][0], "doctor_logs_services")

            out = await T._tool_strata_view_context({"product": "doctor", "path": "/partition/monofs"})
            self.assertIn("Partition monofs", out)

            out = await T._tool_strata_view_context({"product": "guardian", "path": "/?partition=monofs&panel=Drift"})
            self.assertIn("Partition monofs", out)

            out = await T._tool_strata_view_context({"product": "mono_fs", "path": "/cluster"})
            self.assertIn("View: MonoFS", out)

            out = await T._tool_strata_view_context({"context": "LB Edge | /x"})
            self.assertIn("View: LB Edge", out)

            out = await T._tool_strata_view_context({"product": "strata", "path": "/"})
            self.assertIn("View: Strata", out)

            out = await T._tool_strata_view_context({"product": "nope"})
            self.assertIn("Unknown Ask Strata view", out)

    async def test_guardian_simple_tools(self):
        with patch.object(T, "_guardian_get", AsyncMock(return_value="data")):
            self.assertEqual(await T._tool_guardian_overview({}), "data")
            self.assertEqual(await T._tool_guardian_partitions({}), "data")
            self.assertEqual(await T._tool_guardian_pushers({}), "data")
            self.assertEqual(await T._tool_guardian_catalog({}), "data")
        with patch.object(T, "_guardian_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("overview query failed", await T._tool_guardian_overview({}))
            self.assertIn("partition list failed", await T._tool_guardian_partitions({}))
            self.assertIn("pushers query failed", await T._tool_guardian_pushers({}))
            self.assertIn("catalog query failed", await T._tool_guardian_catalog({}))

    async def test_guardian_partition_detail_validation(self):
        self.assertEqual(
            await T._tool_guardian_partition_detail({}), "Error: partition name is required"
        )
        self.assertIn(
            "include must be",
            await T._tool_guardian_partition_detail(
                {"partition": "p", "include": "bogus"}
            ),
        )
        self.assertIn(
            "asset requires intent",
            await T._tool_guardian_partition_detail(
                {"partition": "p", "asset": "a"}
            ),
        )
        with patch.object(T, "_guardian_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "failed: x",
                await T._tool_guardian_partition_detail({"partition": "p"}),
            )

    async def test_guardian_partition_detail_branches(self):
        payload = {
            "partition": {"manifest": {"metadata": {"name": "monofs"}}},
            "health": {"status": "healthy"},
            "intents": [
                {
                    "name": "router",
                    "manifest": {"spec": {"assets": [{"name": "router-a", "cpu": 1}]}},
                    "assets": [{"name": "router-a", "status": "ready"}],
                }
            ],
        }
        with patch.object(T, "_guardian_get", AsyncMock(return_value="not json")):
            self.assertEqual(
                await T._tool_guardian_partition_detail({"partition": "p"}), "not json"
            )
        with patch.object(T, "_guardian_get", AsyncMock(return_value=json.dumps({"foo": 1}))):
            self.assertIn(
                "foo",
                await T._tool_guardian_partition_detail({"partition": "p"}),
            )
        with patch.object(T, "_guardian_get", AsyncMock(return_value=json.dumps(payload))):
            summary = json.loads(
                await T._tool_guardian_partition_detail({"partition": "p"})
            )
            self.assertEqual(summary["partition"], "monofs")
            self.assertIn(
                "intent 'missing' not found",
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "missing"}
                ),
            )
            manifest = json.loads(
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "router"}
                )
            )
            self.assertEqual(manifest["intent"], "router")
            self.assertIn(
                "asset 'missing' not found",
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "router", "asset": "missing"}
                ),
            )
            filtered = json.loads(
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "router", "asset": "router-a", "include": "manifest"}
                )
            )
            self.assertEqual(filtered["assets"][0]["name"], "router-a")
            self.assertIn(
                "include=manifest requires intent",
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "include": "manifest"}
                ),
            )
            full = json.loads(
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "router", "include": "full"}
                )
            )
            self.assertEqual(full["name"], "router")
            full_asset = json.loads(
                await T._tool_guardian_partition_detail(
                    {
                        "partition": "p",
                        "intent": "router",
                        "asset": "router-a",
                        "include": "full",
                    }
                )
            )
            self.assertEqual(full_asset["assets"][0]["name"], "router-a")
            self.assertIn(
                "intent 'missing' not found",
                await T._tool_guardian_partition_detail(
                    {"partition": "p", "intent": "missing", "include": "full"}
                ),
            )
            self.assertIn(
                "asset 'missing' not found",
                await T._tool_guardian_partition_detail(
                    {
                        "partition": "p",
                        "intent": "router",
                        "asset": "missing",
                        "include": "full",
                    }
                ),
            )

    async def test_guardian_partition_detail_truncation_hints(self):
        big = "x" * 140000
        payload = {
            "partition": {"manifest": {"metadata": {"name": "monofs"}}},
            "intents": [
                {
                    "name": "router",
                    "manifest": {"spec": {"assets": [{"name": "a", "blob": big}]}},
                    "assets": [],
                }
            ],
        }
        with patch.object(T, "_guardian_get", AsyncMock(return_value=json.dumps(payload))):
            out = await T._tool_guardian_partition_detail(
                {"partition": "p", "intent": "router", "include": "manifest"}
            )
        self.assertIn("Hint: add asset=", out)

        payload["intents"][0]["assets"] = [{"name": "a", "blob": big}]
        with patch.object(T, "_guardian_get", AsyncMock(return_value=json.dumps(payload))):
            out = await T._tool_guardian_partition_detail(
                {"partition": "p", "intent": "router", "include": "full"}
            )
        self.assertIn("Hint: this was include=full", out)

    async def test_guardian_mutation_and_activity(self):
        with patch.object(T, "_guardian_post", AsyncMock(return_value="ok")) as post:
            self.assertEqual(
                await T._tool_guardian_reconcile({"partition": "monofs"}), "ok"
            )
            post.assert_awaited_once()
        self.assertEqual(
            await T._tool_guardian_reconcile({}), "Error: partition name is required"
        )
        with patch.object(T, "_guardian_post", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "failed: x", await T._tool_guardian_reconcile({"partition": "m"})
            )

        self.assertIn(
            "both partition and intent",
            await T._tool_guardian_intent_activity({"partition": "p"}),
        )
        with patch.object(T, "_guardian_get", AsyncMock(return_value="activity")):
            self.assertEqual(
                await T._tool_guardian_intent_activity(
                    {"partition": "p", "intent": "i"}
                ),
                "activity",
            )
        with patch.object(T, "_guardian_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "failed: x",
                await T._tool_guardian_intent_activity(
                    {"partition": "p", "intent": "i"}
                ),
            )

    async def test_guardian_rollouts_and_history(self):
        for fn in (T._tool_guardian_partition_rollouts, T._tool_guardian_partition_history):
            self.assertEqual(await fn({}), "Error: partition name is required")
            with patch.object(T, "_guardian_get", AsyncMock(return_value="data")) as get:
                self.assertEqual(await fn({"partition": "p", "since": "2026-01-01", "limit": 5}), "data")
                self.assertIn("since=", get.await_args.args[0])
            with patch.object(T, "_guardian_get", AsyncMock(side_effect=RuntimeError("x"))):
                self.assertIn("failed: x", await fn({"partition": "p"}))

    async def test_guardian_command_tools(self):
        self.assertEqual(
            await T._tool_guardian_asset_describe({}), "Error: type is required"
        )
        with patch.object(T, "_guardianctl_base_command", return_value=None):
            self.assertIn(
                "binary not found",
                await T._tool_guardian_asset_describe({"type": "Compute"}),
            )
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="described")
        ) as run, patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertEqual(
                await T._tool_guardian_asset_describe(
                    {"type": "Compute", "partition": "p", "intent": "i", "asset": "a"}
                ),
                "described",
            )
            self.assertIn("-asset", run.await_args.args[0])
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("x"))
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertIn(
                "failed: x", await T._tool_guardian_asset_describe({"type": "Compute"})
            )

        self.assertEqual(
            await T._tool_guardian_intent_plan({}), "Error: partition is required"
        )
        with patch.object(T, "_guardianctl_base_command", return_value=None):
            self.assertIn(
                "binary not found",
                await T._tool_guardian_intent_plan({"partition": "p"}),
            )
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="plan")
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertEqual(
                await T._tool_guardian_intent_plan({"partition": "p"}), "plan"
            )
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("x"))
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertIn(
                "failed: x", await T._tool_guardian_intent_plan({"partition": "p"})
            )

        with patch.object(T, "_guardianctl_base_command", return_value=None):
            self.assertIn(
                "binary not found", await T._tool_guardian_partition_validate({})
            )
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="valid")
        ) as run, patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertEqual(await T._tool_guardian_partition_validate({}), "valid")
            self.assertIn("validate-local", run.await_args.args[0])
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("x"))
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            self.assertIn(
                "failed: x", await T._tool_guardian_partition_validate({"root": "/r"})
            )

    async def test_guardian_deploy_partition(self):
        self.assertEqual(
            await T._tool_guardian_deploy_partition({}),
            "Error: partition_dir is required",
        )
        with patch.object(T, "_guardianctl_base_command", return_value=None):
            self.assertIn(
                "binary not found",
                await T._tool_guardian_deploy_partition({"partition_dir": "/x"}),
            )
        with patch.object(T, "_guardianctl_base_command", return_value=["g"]):
            out = await T._tool_guardian_deploy_partition(
                {"partition_dir": "/x/y", "partition": "p"}
            )
        self.assertIn("No commands were executed", out)
        self.assertIn("g partition push -dir /x/y", out)

        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="ok")
        ) as run, patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            out = await T._tool_guardian_deploy_partition(
                {
                    "partition_dir": "/x/y",
                    "partition": "p",
                    "plan_only": False,
                    "include_secrets": True,
                    "remove_missing": False,
                }
            )
        self.assertIn("Step 1", out)
        self.assertEqual(run.await_count, 3)

        with patch.object(T, "_guardianctl_base_command", return_value=["g"]), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="Error: nope")
        ), patch.object(T, "_monofs_env", AsyncMock(return_value={})):
            out = await T._tool_guardian_deploy_partition(
                {"partition_dir": "/x/y", "partition": "p", "plan_only": False}
            )
        self.assertIn("Error: nope", out)

    async def test_doctor_logs_services(self):
        with patch.object(
            T,
            "_doctor_get",
            AsyncMock(return_value=json.dumps({"services": ["a"], "partitions": ["p"]})),
        ):
            out = json.loads(await T._tool_doctor_logs_services({"partition": "monofs"}))
        self.assertEqual(out["service_count"], 1)
        self.assertIn("note", out)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("query failed: x", await T._tool_doctor_logs_services({}))

    async def test_doctor_logs_search(self):
        with patch.object(
            T, "_doctor_get", AsyncMock(return_value=json.dumps({"results": []}))
        ):
            out = json.loads(await T._tool_doctor_logs_search({}))
        self.assertEqual(out["returned"], 0)
        self.assertEqual(out["filters"]["partition"], "")

        with patch.object(T, "_doctor_get", AsyncMock(return_value="not json")):
            self.assertEqual(
                await T._tool_doctor_logs_search({}),
                "Doctor returned a non-JSON log payload.",
            )

        records = [
            {"service": "monofs.a", "attributes": {"guardian.component": "monofs-router"}},
            {"service": "doctor.x", "attributes": {}},
        ]
        with patch.object(
            T, "_doctor_get", AsyncMock(return_value=json.dumps({"results": records}))
        ):
            out = json.loads(
                await T._tool_doctor_logs_search(
                    {"component": "monofs-router", "limit": 1}
                )
            )
        self.assertEqual(out["returned"], 1)

        # Fully-qualified service selector with no result triggers a broad retry.
        responses = [
            json.dumps({"results": []}),
            json.dumps({"results": [{"service": "monofs.router-a"}]}),
        ]
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=responses)):
            out = json.loads(
                await T._tool_doctor_logs_search({"service": "monofs.router-a"})
            )
        self.assertEqual(out["returned"], 1)

        # Partition fallback scans unfiltered and matches locally.
        responses = [
            json.dumps({"results": []}),
            json.dumps({"results": [{"partition": "monofs"}]}),
        ]
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=responses)):
            out = json.loads(
                await T._tool_doctor_logs_search({"partition": "monofs"})
            )
        self.assertEqual(out["returned"], 1)

        # Fallback exception is swallowed.
        with patch.object(
            T,
            "_doctor_get",
            AsyncMock(side_effect=[json.dumps({"results": []}), RuntimeError("fallback")]),
        ):
            out = json.loads(
                await T._tool_doctor_logs_search({"partition": "monofs"})
            )
        self.assertEqual(out["returned"], 0)

        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("total"))):
            self.assertIn("log search failed: total", await T._tool_doctor_logs_search({}))

    async def test_doctor_logql_query_and_schema(self):
        self.assertIn(
            "LogQL query is required", await T._tool_doctor_logql_query({})
        )
        stream = json.dumps(
            {"data": {"resultType": "streams", "result": [{"stream": {}, "values": [["1", "x"]]}]}}
        )
        with patch.object(T, "_doctor_get", AsyncMock(return_value=stream)):
            out = json.loads(
                await T._tool_doctor_logql_query(
                    {"query": "{x=\".+\"}", "start": "s", "end": "e", "limit": 5}
                )
            )
        self.assertEqual(out["lines"], 1)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("LogQL query failed: x", await T._tool_doctor_logql_query({"query": "{}"}))

        labels = {"data": ["level", "service", "other"]}
        values = {"data": ["warn", "error"]}
        with patch.object(
            T, "_doctor_get", AsyncMock(side_effect=[json.dumps(labels), json.dumps(values), RuntimeError("v")])
        ):
            out = json.loads(await T._tool_doctor_logql_schema({}))
        self.assertIn("level", out["labels"])
        self.assertEqual(out["values"]["level"], ["warn", "error"])
        self.assertEqual(out["values"]["service"], [])

        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps({"data": "x"}))):
            out = await T._tool_doctor_logql_schema({})
        self.assertIn("data", out)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("labels query failed: x", await T._tool_doctor_logql_schema({}))

    async def test_doctor_label_values(self):
        self.assertIn(
            "label is required", await T._tool_doctor_logql_label_values({})
        )
        with patch.object(T, "_doctor_get", AsyncMock(return_value="vals")) as get:
            self.assertEqual(
                await T._tool_doctor_logql_label_values(
                    {"label": "level", "start": "s", "end": "e"}
                ),
                "vals",
            )
            self.assertIn("start=", get.await_args.args[0])
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "label-values query failed: x",
                await T._tool_doctor_logql_label_values({"label": "level"}),
            )

    async def test_doctor_traceql_tools(self):
        traces = json.dumps({"traces": [{"traceID": "a"}]})
        with patch.object(T, "_doctor_get", AsyncMock(return_value=traces)):
            out = json.loads(
                await T._tool_doctor_traceql_query(
                    {
                        "query": "{x}",
                        "limit": 5,
                        "spans_per_trace": 2,
                        "start": "s",
                        "end": "e",
                    }
                )
            )
        self.assertEqual(out["count"], 1)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "TraceQL query failed: x", await T._tool_doctor_traceql_query({})
            )

        with patch.object(T, "_doctor_get", AsyncMock(return_value="tags")) as get:
            self.assertEqual(
                await T._tool_doctor_traceql_tags({"start": "s", "end": "e"}),
                "tags",
            )
            self.assertIn("?", get.await_args.args[0])
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "tag query failed: x", await T._tool_doctor_traceql_tags({})
            )

        self.assertIn(
            "TraceQL metrics query is required",
            await T._tool_doctor_traceql_metrics({}),
        )
        series = json.dumps({"series": [{"labels": [], "samples": []}]})
        with patch.object(T, "_doctor_get", AsyncMock(return_value=series)):
            out = json.loads(
                await T._tool_doctor_traceql_metrics(
                    {"query": "{x}", "start": "s", "end": "e", "step": "30s"}
                )
            )
        self.assertEqual(out["series"], 1)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "TraceQL metrics query failed: x",
                await T._tool_doctor_traceql_metrics({"query": "{x}"}),
            )

    async def test_doctor_metrics_tools(self):
        self.assertEqual(
            await T._tool_doctor_metrics_query({}), "Error: promql query is required"
        )
        vector = json.dumps(
            {"data": {"resultType": "vector", "result": [{"metric": {"job": "j"}, "value": [1, "2"]}]}}
        )
        with patch.object(T, "_doctor_get", AsyncMock(return_value=vector)) as get:
            out = json.loads(await T._tool_doctor_metrics_query({"promql": "up"}))
            self.assertIn("/api/v1/query?", get.await_args.args[0])
            out = json.loads(
                await T._tool_doctor_metrics_query(
                    {"promql": "up", "start": "s", "end": "e"}
                )
            )
            self.assertIn("query_range", get.await_args.args[0])
            raw = await T._tool_doctor_metrics_query({"promql": "up", "compact": False})
        self.assertEqual(raw, vector)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("metrics query failed: x", await T._tool_doctor_metrics_query({"promql": "up"}))

        names = json.dumps({"data": ["cpu_total", "memory_usage", "other"]})
        with patch.object(T, "_doctor_get", AsyncMock(return_value=names)):
            out = json.loads(
                await T._tool_doctor_metrics_names({"search": "mem", "limit": 1})
            )
        self.assertEqual(out["count"], 1)
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps({"data": "x"}))):
            self.assertIn("data", await T._tool_doctor_metrics_names({}))
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("metric-name query failed: x", await T._tool_doctor_metrics_names({}))

        with patch.object(T, "_doctor_get", AsyncMock(return_value="labels")) as get:
            self.assertEqual(
                await T._tool_doctor_metrics_labels({"match": "up"}), "labels"
            )
            self.assertIn("match", get.await_args.args[0])
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("metric-label query failed: x", await T._tool_doctor_metrics_labels({}))

    async def test_doctor_traces_recent(self):
        traces = {
            "traces": [
                {"trace_id": "a", "error_count": 2},
                {"trace_id": "b", "error_count": 0},
            ]
        }
        async def fake_status(trace_id, tenant="default"):
            return {
                "span_count": 1,
                "error_count": 2 if trace_id == "a" else 0,
            }

        with patch.object(
            T, "_doctor_get", AsyncMock(return_value=json.dumps(traces))
        ), patch.object(T, "_trace_status_summary", side_effect=fake_status):
            out = json.loads(await T._tool_doctor_traces_recent({}))
        self.assertEqual(out["scanned"], 2)
        self.assertEqual(out["error_summary"]["error_spans"], 2)

        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(traces))), patch.object(
            T, "_trace_status_summary", side_effect=fake_status
        ):
            out = json.loads(
                await T._tool_doctor_traces_recent({"errors_only": True})
            )
        self.assertEqual(out["returned"], 1)

        with patch.object(T, "_doctor_get", AsyncMock(return_value="raw")):
            self.assertEqual(
                await T._tool_doctor_traces_recent({"include_span_status": False}),
                "raw",
            )
        with patch.object(T, "_doctor_get", AsyncMock(return_value="not json")):
            self.assertEqual(
                await T._tool_doctor_traces_recent({}), "not json"
            )
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps({"traces": "x"}))):
            self.assertEqual(
                await T._tool_doctor_traces_recent({}), json.dumps({"traces": "x"})
            )
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "query failed after", await T._tool_doctor_traces_recent({})
            )

    async def test_doctor_trace_detail(self):
        self.assertEqual(
            await T._tool_doctor_trace_detail({}), "Error: trace_id is required"
        )
        payload = {
            "trace_id": "abc",
            "spans": [
                {
                    "span_id": "1",
                    "parent_span_id": "",
                    "service": "svc",
                    "name": "GET",
                    "status_code": "STATUS_CODE_ERROR",
                }
            ],
        }
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(payload))):
            out = json.loads(await T._tool_doctor_trace_detail({"trace_id": "abc"}))
        self.assertIn("spans_preview", out)
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(payload))):
            out = json.loads(
                await T._tool_doctor_trace_detail(
                    {"trace_id": "abc", "summarize_tree": False}
                )
            )
        self.assertEqual(out["trace_id"], "abc")
        with patch.object(T, "_doctor_get", AsyncMock(return_value="not json")):
            self.assertEqual(
                await T._tool_doctor_trace_detail({"trace_id": "abc"}), "not json"
            )
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "failed: x",
                await T._tool_doctor_trace_detail({"trace_id": "abc"}),
            )

    async def test_doctor_guardian_events_and_analysis(self):
        with patch.object(T, "_doctor_get", AsyncMock(return_value="events")) as get:
            self.assertEqual(
                await T._tool_doctor_guardian_events({"partition": "p"}), "events"
            )
            self.assertIn("partition=p", get.await_args.args[0])
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "events query failed: x", await T._tool_doctor_guardian_events({})
            )

        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "analysis failed: x", await T._tool_doctor_event_analysis({})
            )
        with patch.object(T, "_doctor_get", AsyncMock(return_value="not json")):
            self.assertIn(
                "non-JSON event payload",
                await T._tool_doctor_event_analysis({}),
            )
        payload = json.dumps(
            {
                "events": [
                    {"partition": "monofs", "level": "error", "message": "boom"},
                    {"partition": "monofs", "level": "ok", "message": "fine"},
                ]
            }
        )
        with patch.object(T, "_doctor_get", AsyncMock(return_value=payload)):
            out = await T._tool_doctor_event_analysis({"partition": "monofs"})
        self.assertIn("Analyzed 2 Guardian events", out)

    async def test_doctor_alerts(self):
        alert_list = [
            {
                "status": "firing",
                "labels": {"alertname": "A", "partition": "p"},
                "annotations": {"summary": "s"},
            },
            {"status": "resolved", "alertname": "B"},
            "skip",
        ]
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(alert_list))):
            out = json.loads(await T._tool_doctor_alerts({}))
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["firing_count"], 1)
        with patch.object(
            T,
            "_doctor_get",
            AsyncMock(return_value=json.dumps({"alerts": [{"status": "pending"}]})),
        ):
            out = json.loads(await T._tool_doctor_alerts({"status": "firing"}))
        self.assertEqual(out["count"], 0)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("alerts query failed: x", await T._tool_doctor_alerts({}))

    async def test_doctor_slos(self):
        slos = {
            "slos": [
                {
                    "id": "1",
                    "name": "SLO",
                    "status": {"state": "good", "sli": 0.99},
                },
                {"id": "2", "status": "healthy"},
                "skip",
            ]
        }
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(slos))):
            out = json.loads(await T._tool_doctor_slos({}))
        self.assertEqual(out["count"], 2)
        self.assertEqual(out["slos"][0]["state"], "good")
        self.assertEqual(out["slos"][1]["state"], "healthy")
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps([]))):
            self.assertEqual(json.loads(await T._tool_doctor_slos({}))["count"], 0)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("SLOs query failed: x", await T._tool_doctor_slos({}))

    async def test_doctor_probes(self):
        probes = {
            "pusherSummary": {"ok": 1},
            "probes": [
                {"partition": "p", "healthy": False},
                {"targetPartition": "p", "status": "down"},
                {"partition": "other", "healthy": True},
                "skip",
            ],
        }
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(probes))):
            out = json.loads(
                await T._tool_doctor_probes({"partition": "p", "failing_only": True})
            )
        self.assertEqual(out["count"], 2)
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps({}))):
            out = json.loads(await T._tool_doctor_probes({}))
        self.assertEqual(out["count"], 0)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("probes query failed: x", await T._tool_doctor_probes({}))

    async def test_doctor_services_discover(self):
        services = {
            "services": [
                {"partition": "p", "name": "p.a"},
                {"name": "p.b"},
                {"partition": "other", "name": "x"},
            ]
        }
        with patch.object(T, "_doctor_get", AsyncMock(return_value=json.dumps(services))):
            out = json.loads(
                await T._tool_doctor_services_discover({"partition": "p", "window": "2h"})
            )
        self.assertEqual(out["total_services"], 2)
        with patch.object(T, "_doctor_get", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn(
                "service discovery failed: x",
                await T._tool_doctor_services_discover({}),
            )

    async def test_doctor_sql_query(self):
        self.assertEqual(await T._tool_doctor_sql_query({}), "Error: sql query is required")
        self.assertIn(
            "only read-only",
            await T._tool_doctor_sql_query({"sql": "DELETE FROM x"}),
        )
        self.assertIn(
            "multiple SQL statements",
            await T._tool_doctor_sql_query({"sql": "SELECT 1; SELECT 2"}),
        )
        self.assertIn(
            "DDL/DML", await T._tool_doctor_sql_query({"sql": "SELECT * FROM x WHERE y = DROP"})
        )
        with patch.object(
            T, "_doctor_post", AsyncMock(return_value=json.dumps({"nodes": [1], "rows": []}))
        ) as post:
            out = json.loads(
                await T._tool_doctor_sql_query(
                    {"sql": "SELECT 1;", "from": "s", "to": "e", "limit": 10}
                )
            )
        self.assertIn("note", out)
        self.assertEqual(post.await_args.args[1]["sql"], "SELECT 1")
        with patch.object(T, "_doctor_post", AsyncMock(side_effect=RuntimeError("x"))):
            self.assertIn("SQL query failed: x", await T._tool_doctor_sql_query({"sql": "SELECT 1"}))

    async def test_doctor_graph_validate_content(self):
        self.assertIn(
            "provide path=", await T._tool_doctor_graph_validate({})
        )
        valid = json.dumps(
            {
                "title": "t",
                "query": "q",
                "partitions": ["monofs"],
            }
        )
        out = await T._tool_doctor_graph_validate({"content": valid, "format": "json"})
        self.assertIn("OK", out)
        bad = await T._tool_doctor_graph_validate({"content": "{not json", "format": "json"})
        self.assertIn("could not parse", bad)

    async def test_doctor_graph_validate_paths(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "graph.json"
            path.write_text(
                json.dumps(
                    {"title": "t", "query": "q", "partitions": ["monofs"]}
                ),
                encoding="utf-8",
            )
            out = await T._tool_doctor_graph_validate({"path": str(path)})
        self.assertIn("OK (saved-graph)", out)

        missing = await T._tool_doctor_graph_validate({"path": "/nope/graph.json"})
        self.assertIn("graph file not found", missing)

        # Active draft overlay path.
        entry = SimpleNamespace(deleted=False, content='{"title": "t", "query": "q", "partitions": ["p"]}')
        draft = SimpleNamespace(
            normalize_rel_path=lambda p: p,
            entries={"g.json": entry},
        )
        with patch.object(steve_draft, "get_active_draft", return_value=draft):
            out = await T._tool_doctor_graph_validate({"path": "g.json"})
        self.assertIn("OK", out)

        # Draft entry missing -> falls through to headless socket read.
        draft = SimpleNamespace(normalize_rel_path=lambda p: p, entries={})
        with patch.object(steve_draft, "get_active_draft", return_value=draft), patch.object(
            W, "headless_active", return_value=True
        ), patch.object(
            W,
            "_socket_fs_call",
            AsyncMock(
                return_value={
                    "content": base64.b64encode(
                        b'{"title": "t", "query": "q", "partitions": ["p"]}'
                    )
                }
            ),
        ):
            out = await T._tool_doctor_graph_validate({"path": "g.json"})
        self.assertIn("OK", out)

        with patch.object(steve_draft, "get_active_draft", return_value=None), patch.object(
            W, "headless_active", return_value=True
        ), patch.object(
            W, "_socket_fs_call", AsyncMock(side_effect=RuntimeError("no socket"))
        ):
            out = await T._tool_doctor_graph_validate({"path": "g.json"})
        self.assertIn("graph file not found", out)

    async def test_nightwatch_tools(self):
        with patch.object(settings, "nightwatch_url", ""):
            self.assertIn("not configured", await T._tool_nightwatch_overview({}))

        with patch.object(settings, "nightwatch_url", "http://nw"), patch.object(
            settings, "nightwatch_proxy_token", "tok"
        ):
            client = FakeAsyncClient([FakeResponse(200, text="data")])
            with patch.object(T.httpx, "AsyncClient", _client_factory(client)):
                self.assertEqual(await T._tool_nightwatch_overview({}), "data")
            client = FakeAsyncClient(exc=RuntimeError("down"))
            with patch.object(T.httpx, "AsyncClient", _client_factory(client)):
                self.assertIn(
                    "Nightwatch request failed: down",
                    await T._tool_nightwatch_overview({}),
                )

        with patch.object(T, "_nightwatch_get", AsyncMock(return_value="listed")) as get:
            self.assertEqual(
                await T._tool_nightwatch_incidents(
                    {"status": "open", "partition": "p", "limit": 5}
                ),
                "listed",
            )
            self.assertEqual(get.await_args.args[1]["status"], "open")
            self.assertEqual(
                await T._tool_nightwatch_activity(
                    {"since": "2026-01-01", "partition": "p"}
                ),
                "listed",
            )
            self.assertEqual(get.await_args.args[1]["since"], "2026-01-01")

        self.assertEqual(
            await T._tool_nightwatch_incident_detail({}),
            "Error: incident_id is required",
        )
        with patch.object(T, "_nightwatch_get", AsyncMock(return_value="detail")) as get:
            self.assertEqual(
                await T._tool_nightwatch_incident_detail({"incident_id": "abc def"}),
                "detail",
            )
            self.assertIn("abc+def", get.await_args.args[0])

    async def test_monofs_tools(self):
        self.assertEqual(await T._tool_monofs_search({}), "Error: query is required")
        with patch.object(T, "_monofs_env", AsyncMock(return_value={})), patch.object(
            T, "_run_subprocess", AsyncMock(return_value="hits")
        ) as run:
            out = await T._tool_monofs_search(
                {
                    "query": "q",
                    "max_results": 5,
                    "file_pattern": "*.go",
                    "case_sensitive": "true",
                    "regex": "yes",
                }
            )
        self.assertEqual(out, "hits")
        self.assertIn("--regex", run.await_args.args[0])
        with patch.object(T, "_monofs_env", AsyncMock(return_value={})), patch.object(
            T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("x"))
        ):
            self.assertIn("MonoFS search failed: x", await T._tool_monofs_search({"query": "q"}))

        for fn, label in (
            (T._tool_monofs_status, "status"),
            (T._tool_monofs_refs, "refs"),
        ):
            with patch.object(T, "_monofs_env", AsyncMock(return_value={})), patch.object(
                T, "_run_subprocess", AsyncMock(return_value="ok")
            ):
                self.assertEqual(await fn({}), "ok")
            with patch.object(T, "_monofs_env", AsyncMock(return_value={})), patch.object(
                T, "_run_subprocess", AsyncMock(side_effect=RuntimeError("x"))
            ):
                self.assertIn(f"MonoFS {label} failed: x", await fn({}))

    async def test_remote_vscode_plan(self):
        with patch.object(T.shutil, "which", return_value=None):
            out = await T._tool_remote_vscode_plan({})
        self.assertIn("code-server mode", out)
        with patch.object(T.shutil, "which", return_value="/usr/bin/code"):
            out = await T._tool_remote_vscode_plan(
                {"host": "h", "user": "u", "workspace_dir": "/w"}
            )
        self.assertIn("SSH mode", out)
        out = await T._tool_remote_vscode_plan(
            {"method": "code_tunnel", "host": "h", "user": "u"}
        )
        self.assertIn("code tunnel mode", out)
        out = await T._tool_remote_vscode_plan(
            {"method": "code-server", "host": "h", "user": "u", "port": 9000}
        )
        self.assertIn("127.0.0.1:9000", out)

    async def test_remote_vscode_install(self):
        self.assertIn(
            "method must be one of",
            await T._tool_remote_vscode_install({"method": "bogus"}),
        )
        out = await T._tool_remote_vscode_install({})
        self.assertIn("No commands executed", out)
        self.assertIn("code-server", out)
        out = await T._tool_remote_vscode_install({"method": "ssh"})
        self.assertIn("openssh-server", out)
        with patch.object(T, "_run_subprocess", AsyncMock(return_value="ok")) as run:
            out = await T._tool_remote_vscode_install({"plan_only": False})
        self.assertIn("Step 1", out)
        self.assertEqual(run.await_count, 2)
        with patch.object(T, "_run_subprocess", AsyncMock(return_value="Error: nope")):
            out = await T._tool_remote_vscode_install(
                {"method": "ssh", "plan_only": False}
            )
        self.assertIn("Error: nope", out)


# ---------------------------------------------------------------------------
# Registry + dispatcher
# ---------------------------------------------------------------------------

class RegistryTest(unittest.TestCase):
    def test_registry_and_instructions(self):
        self.assertIsNotNone(T.get_skill("guardian_overview"))
        self.assertIsNone(T.get_skill("nope"))
        names = {skill.name for skill in T.skill_list()}
        self.assertIn("doctor_logs_search", names)
        instructions = T.build_tool_instructions({"guardian_overview"})
        self.assertIn("guardian_overview", instructions)
        self.assertNotIn("doctor_logs_search", instructions)

    def test_instructions_extra_category(self):
        skill = T.Skill(
            name="temp_category_tool",
            category="customcat",
            description="temp",
            parameters={"x": "y"},
        )
        T.register(skill)
        try:
            text = T.build_tool_instructions()
            self.assertIn("## CUSTOMCAT TOOLS", text)
            self.assertIn("temp_category_tool(x: y)", text)
            self.assertIn("TOOLS", text)
        finally:
            T._skills.pop("temp_category_tool", None)


class DispatcherTest(unittest.IsolatedAsyncioTestCase):
    async def test_unknown_and_allowed(self):
        self.assertIn(
            "unknown tool 'nope'", await T._execute_tool_impl("nope", {})
        )
        out = await T._execute_tool_impl(
            "guardian_overview", {}, allowed={"doctor_logs_search"}
        )
        self.assertIn("not available to this persona", out)

    async def test_no_handler(self):
        T.register(
            T.Skill(
                name="temp_no_handler",
                category="general",
                description="d",
                parameters={},
            )
        )
        try:
            self.assertIn("has no handler", await T._execute_tool_impl("temp_no_handler", {}))
        finally:
            T._skills.pop("temp_no_handler", None)

    async def test_mutation_gate(self):
        T.register(
            T.Skill(
                name="temp_mutating",
                category="general",
                description="d",
                parameters={},
                mutating=True,
                handler=AsyncMock(return_value="done"),
            )
        )
        try:
            out = await T._execute_tool_impl("temp_mutating", {})
            self.assertIn("mutates system state", out)
            self.assertEqual(
                await T._execute_tool_impl("temp_mutating", {"confirm": True}), "done"
            )
        finally:
            T._skills.pop("temp_mutating", None)

    async def test_auto_confirm(self):
        T.register(
            T.Skill(
                name="temp_auto",
                category="general",
                description="d",
                parameters={},
                mutating=True,
                auto_confirm_key="temp_auto_key",
                handler=AsyncMock(return_value="auto"),
            )
        )
        try:
            with patch.object(T, "runtime_bool", return_value=True):
                self.assertEqual(await T._execute_tool_impl("temp_auto", {}), "auto")
        finally:
            T._skills.pop("temp_auto", None)

    async def test_draft_stage_bypasses_gate(self):
        original = T._skills["workspace_write"]
        T._skills["workspace_write"] = T.Skill(
            name="workspace_write",
            category="workspace",
            description="d",
            parameters={},
            mutating=True,
            handler=AsyncMock(return_value="staged"),
        )
        try:
            with patch.object(
                steve_draft, "get_active_draft", return_value=SimpleNamespace()
            ):
                self.assertEqual(
                    await T._execute_tool_impl("workspace_write", {}), "staged"
                )
        finally:
            T._skills["workspace_write"] = original
        self.assertEqual(T.get_skill("workspace_write").name, "workspace_write")

    async def test_handler_exception(self):
        T.register(
            T.Skill(
                name="temp_raises",
                category="general",
                description="d",
                parameters={},
                handler=AsyncMock(side_effect=RuntimeError("boom")),
            )
        )
        try:
            out = await T._execute_tool_impl("temp_raises", {})
            self.assertIn("execution failed: boom", out)
        finally:
            T._skills.pop("temp_raises", None)

    async def test_execute_tool_audits(self):
        with patch("app.audit.emit") as emit:
            out = await T.execute_tool("guardian_overview", {})
        self.assertIsInstance(out, str)
        self.assertTrue(emit.called)
        with patch("app.audit.emit") as emit:
            out = await T.execute_tool(
                "guardian_overview", {}, allowed={"other"}
            )
        self.assertIn("not available", out)
        self.assertTrue(emit.called)


if __name__ == "__main__":
    unittest.main()
