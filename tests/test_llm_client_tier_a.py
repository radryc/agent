import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.llm import client  # noqa: E402


class ConfigIsolation(unittest.TestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)


class TurnStatsTest(unittest.TestCase):
    def test_record_call_estimates_and_snapshot(self):
        collector = client.TurnStatsCollector()
        collector.record_call(
            model="m",
            content_text="abcdefgh",
            messages=[{"content": "1234"}, {"content": "5678"}, "junk"],
            call_ms=100.0,
        )
        self.assertEqual(collector.completion_tokens, 2)
        self.assertEqual(collector.prompt_tokens, 2)
        self.assertTrue(collector.estimated)
        self.assertEqual(collector.total_tokens, 4)
        self.assertEqual(collector.model, "m")
        snap = collector.snapshot(elapsed_ms=100.0)
        self.assertEqual(snap["llm_calls"], 1)
        self.assertEqual(snap["tokens_per_second"], 20.0)
        self.assertEqual(snap["elapsed_ms"], 100)
        self.assertEqual(snap["llm_ms"], 100)
        self.assertNotIn("prompt_per_second", snap)

    def test_record_call_exact_usage_and_prompt_tps(self):
        collector = client.TurnStatsCollector()
        collector.record_call(
            prompt_tokens=100,
            completion_tokens=50,
            total_tokens=150,
            call_ms=500.0,
            predicted_ms=1000.0,
            prompt_ms=200.0,
            predicted_per_second=42.0,
        )
        snap = collector.snapshot(elapsed_ms=1200.0)
        self.assertFalse(collector.estimated)
        # single call with tps hint wins
        self.assertEqual(snap["tokens_per_second"], 42.0)
        self.assertEqual(snap["prompt_per_second"], 500.0)
        self.assertEqual(snap["llm_ms"], 1000)
        self.assertEqual(snap["total_tokens"], 150)

    def test_snapshot_without_tokens(self):
        collector = client.TurnStatsCollector()
        snap = collector.snapshot(elapsed_ms=10.0)
        self.assertEqual(snap["tokens_per_second"], 0.0)
        self.assertEqual(snap["total_tokens"], 0)

    def test_ensure_fallback_from_text(self):
        collector = client.TurnStatsCollector()
        collector.ensure_fallback_from_text("abcd", model="m")
        self.assertEqual(collector.model, "m")
        self.assertEqual(collector.completion_tokens, 1)
        self.assertTrue(collector.estimated)
        # no-op when completion already known
        collector.ensure_fallback_from_text("abcdefgh")
        self.assertEqual(collector.completion_tokens, 1)

    def test_bind_turn_stats_context(self):
        with client.bind_turn_stats() as collector:
            self.assertIs(client.get_active_turn_stats(), collector)
        self.assertIsNone(client.get_active_turn_stats())
        existing = client.TurnStatsCollector()
        with client.bind_turn_stats(existing) as bound:
            self.assertIs(bound, existing)


class ParseAndConfigTest(ConfigIsolation):
    def test_parse_json_object(self):
        self.assertEqual(client._parse_json_object({"a": 1}, what="x"), {"a": 1})
        self.assertEqual(client._parse_json_object("", what="x"), {})
        self.assertEqual(client._parse_json_object("not json", what="x"), {})
        self.assertEqual(client._parse_json_object("[1]", what="x"), {})
        self.assertEqual(client._parse_json_object('{"a": 1}', what="x"), {"a": 1})

    def test_provider_profiles_skips_empty_and_non_dict(self):
        config._runtime_overrides["llm_providers_json"] = json.dumps(
            {"ok": "http://x", "obj": {"base_url": "http://y"}, "": "skip", "num": 5}
        )
        profiles = client.provider_profiles()
        self.assertEqual(profiles["ok"], {"base_url": "http://x"})
        self.assertEqual(profiles["obj"], {"base_url": "http://y"})
        self.assertNotIn("", profiles)
        self.assertNotIn("num", profiles)

    def test_infer_paths(self):
        self.assertEqual(
            client._infer_paths("https://x/v1beta/openai"),
            ("/chat/completions", "/models"),
        )
        self.assertEqual(
            client._infer_paths("http://llm:8080"),
            ("/v1/chat/completions", "/v1/models"),
        )
        self.assertEqual(
            client._infer_paths("http://x", chat_path="/custom", models_path="/m"),
            ("/custom", "/m"),
        )

    def test_local_config_reads_runtime_overrides(self):
        config._runtime_overrides.update(
            {
                "llm_base_url": "http://local:9000",
                "llm_model": "custom-model",
                "llm_api_key": "key",
                "llm_request_extra": '{"chat_template_kwargs": {"x": 1}}',
            }
        )
        cfg = client._local_config()
        self.assertEqual(cfg["base_url"], "http://local:9000")
        self.assertEqual(cfg["model"], "custom-model")
        self.assertEqual(cfg["api_key"], "key")
        self.assertEqual(cfg["extra"], {"chat_template_kwargs": {"x": 1}})
        self.assertTrue(cfg["supports_grammar"])

    def test_fallback_config_direct_and_provider(self):
        config._runtime_overrides.update(
            {
                "llm_fallback_provider": "",
                "llm_fallback_base_url": "https://fallback.example",
                "llm_fallback_model": "fb",
                "llm_fallback_api_key": "k",
            }
        )
        cfg = client._fallback_config()
        self.assertEqual(cfg["id"], "fallback")
        self.assertEqual(cfg["model"], "fb")
        self.assertFalse(cfg["supports_grammar"])

        config._runtime_overrides["llm_providers_json"] = json.dumps(
            {"p": {"base_url": "https://p.example", "model": "pm"}}
        )
        config._runtime_overrides["llm_fallback_provider"] = "p"
        cfg2 = client._fallback_config()
        self.assertEqual(cfg2["id"], "provider:p")

    def test_provider_config_case_insensitive_and_errors(self):
        config._runtime_overrides["llm_providers_json"] = json.dumps(
            {
                "Qwen": {
                    "url": "https://qwen.example",
                    "model": "",
                    "supports_grammar": True,
                    "extra": {"x": 1},
                },
                "nourl": {"model": "m"},
            }
        )
        cfg = client._provider_config("qwen")
        self.assertEqual(cfg["id"], "provider:Qwen")
        self.assertEqual(cfg["model"], "Qwen")
        self.assertTrue(cfg["supports_grammar"])
        self.assertEqual(cfg["extra"], {"x": 1})
        with self.assertRaises(ValueError):
            client._provider_config("missing")
        with self.assertRaises(ValueError):
            client._provider_config("nourl")

    def test_steve_profile(self):
        config._runtime_overrides.update(
            {
                "steve_llm_base_url": "https://steve.example",
                "steve_llm_model": "steve-model",
                "steve_llm_api_key": "sk",
            }
        )
        cfg = client.profile_config("steve")
        self.assertEqual(cfg["id"], "steve")
        self.assertEqual(cfg["model"], "steve-model")
        self.assertFalse(cfg["supports_grammar"])

    def test_profile_supports_grammar_and_label_errors(self):
        self.assertFalse(client.profile_supports_grammar("provider:missing"))
        self.assertEqual(client.profile_label("provider:missing"), "provider:missing")
        self.assertTrue(client.profile_supports_grammar("local"))

    def test_profile_available_variants(self):
        self.assertTrue(client.profile_available("local"))
        config._runtime_overrides["llm_providers_json"] = json.dumps(
            {
                "nokey": {"base_url": "https://remote.example"},
                "key": {"base_url": "https://remote2.example", "api_key": "k"},
                "localish": {"base_url": "http://localhost:9000"},
                "empty": {"model": "m"},
            }
        )
        self.assertFalse(client.profile_available("provider:nokey"))
        self.assertTrue(client.profile_available("provider:key"))
        self.assertTrue(client.profile_available("provider:localish"))
        self.assertFalse(client.profile_available("provider:empty"))
        self.assertFalse(client.profile_available("provider:missing"))

    def test_llm_mode_helpers(self):
        config._runtime_overrides.update(
            {
                "llm_mode": "external",
                "llm_fallback_provider": "",
                "llm_fallback_base_url": "https://api.example.com",
                "llm_fallback_api_key": "k",
            }
        )
        self.assertTrue(client.external_only())
        self.assertEqual(client.external_profile(), "fallback")
        self.assertTrue(client.fallback_ready())

        config._runtime_overrides["llm_mode"] = "hybrid"
        self.assertTrue(client.hybrid_enabled())
        self.assertTrue(client.fallback_ready())

        config._runtime_overrides["llm_mode"] = "local"
        self.assertFalse(client.fallback_ready())

    def test_hybrid_and_round_limits(self):
        config._runtime_overrides["llm_hybrid_after_rounds"] = "bad"
        self.assertEqual(client.hybrid_after_rounds(), 3)
        config._runtime_overrides["llm_hybrid_after_rounds"] = "5"
        self.assertEqual(client.hybrid_after_rounds(), 5)
        config._runtime_overrides["llm_max_tool_rounds"] = "0"
        self.assertEqual(client.max_tool_rounds(), 1)
        config._runtime_overrides["llm_max_tool_rounds"] = "bad"
        self.assertEqual(client.max_tool_rounds(), 5)

    def test_available_profiles(self):
        config._runtime_overrides.update(
            {
                "llm_mode": "external",
                "llm_fallback_base_url": "",
                "llm_fallback_provider": "",
                "llm_providers_json": json.dumps(
                    {
                        "ok": {"base_url": "https://ok.example", "api_key": "k"},
                        "bad": {"model": "x"},
                    }
                ),
            }
        )
        profiles = client.available_profiles()
        ids = {p["id"] for p in profiles}
        self.assertIn("local", ids)
        self.assertIn("fallback", ids)
        self.assertIn("provider:ok", ids)
        self.assertNotIn("provider:bad", ids)
        local = next(p for p in profiles if p["id"] == "local")
        self.assertFalse(local["available"])
        self.assertIn("disabled", local["label"])

    def test_available_profiles_misconfigured_provider(self):
        config._runtime_overrides.update(
            {"llm_fallback_provider": "missing", "llm_providers_json": "{}"}
        )
        profiles = client.available_profiles()
        fallback = next(p for p in profiles if p["id"] == "fallback")
        self.assertFalse(fallback["available"])


class ClientsAndRedactionTest(ConfigIsolation):
    def setUp(self):
        super().setUp()
        client._clients.clear()

    def tearDown(self):
        client._clients.clear()
        super().tearDown()

    def test_auth_headers(self):
        self.assertEqual(client._auth_headers({}), {})
        self.assertEqual(
            client._auth_headers({"api_key": "k"}), {"Authorization": "Bearer k"}
        )

    def test_get_client_caches_and_closes(self):
        fake = MagicMock()
        fake.is_closed = False
        fake.aclose = AsyncMock()
        with patch.object(client.httpx, "AsyncClient", return_value=fake) as ctor:
            first, cfg = client._get_client("local")
            second, _ = client._get_client("local")
        self.assertIs(first, fake)
        self.assertIs(second, fake)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(cfg["id"], "local")

        async def run():
            await client.close_client()

        import asyncio

        asyncio.run(run())
        fake.aclose.assert_awaited_once()
        self.assertEqual(client._clients, {})

    def test_get_client_replaces_closed(self):
        closed = MagicMock()
        closed.is_closed = True
        fresh = MagicMock()
        fresh.is_closed = False
        with patch.object(client.httpx, "AsyncClient", side_effect=[fresh]):
            client._clients[("http://llm:8080", "")] = closed
            got, _ = client._get_client("local")
        self.assertIs(got, fresh)

    def test_is_external_llm_url(self):
        self.assertFalse(client.is_external_llm_url(""))
        self.assertFalse(client.is_external_llm_url("not a url"))
        self.assertFalse(client.is_external_llm_url("http://localhost:8080"))
        self.assertFalse(client.is_external_llm_url("http://llm:8080"))
        self.assertFalse(client.is_external_llm_url("http://svc.svc.cluster.local"))
        self.assertFalse(client.is_external_llm_url("http://host.local"))
        self.assertTrue(client.is_external_llm_url("https://api.example.com"))

    def test_redact_messages(self):
        messages = [
            "not-a-dict",
            {"role": "user", "content": "Bearer abcdefghijklmnopqrstuvwxyz"},
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Bearer abcdefghijklmnopqrstuvwxyz"},
                    "raw",
                ],
            },
        ]
        redacted = client._redact_messages(messages)
        self.assertEqual(redacted[0], "not-a-dict")
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", str(redacted[1]))
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", str(redacted[2]))
        self.assertEqual(redacted[2]["content"][1], "raw")


class FakeResponse:
    def __init__(self, payload=None, status_code=200, lines=None):
        self._payload = payload if payload is not None else {}
        self.status_code = status_code
        self._lines = lines or []
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(f"HTTP {self.status_code}")

    async def aiter_lines(self):
        for line in self._lines:
            yield line


class FakeStreamContext:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        return False


class ChatCompletionTest(ConfigIsolation):
    def _config(self, **overrides):
        cfg = {
            "id": "local",
            "base_url": "http://llm:8080",
            "model": "local-model",
            "chat_path": "/v1/chat/completions",
            "supports_grammar": True,
            "extra": {},
        }
        cfg.update(overrides)
        return cfg

    def test_non_stream_success_and_stats(self):
        resp = FakeResponse(
            {
                "model": "resp-model",
                "choices": [{"message": {"content": "hello"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            }
        )
        fake_client = MagicMock()
        fake_client.post = AsyncMock(return_value=resp)
        import asyncio

        async def run():
            with patch.object(
                client, "_get_client", return_value=(fake_client, self._config())
            ), client.bind_turn_stats() as collector:
                out = await client.chat_completion(
                    [{"role": "user", "content": "hi"}], stream=False
                )
                return out, collector

        out, collector = asyncio.run(run())
        self.assertEqual(out, "hello")
        snap = collector.snapshot(elapsed_ms=50.0)
        self.assertEqual(snap["prompt_tokens"], 3)
        self.assertEqual(snap["completion_tokens"], 1)
        self.assertEqual(snap["model"], "resp-model")

    def test_non_stream_reasoning_content_and_grammar_and_extra(self):
        resp = FakeResponse({"choices": [{"message": {"reasoning_content": "thought"}}]})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(return_value=resp)
        cfg = self._config(extra={"top_p": 0.9})
        import asyncio

        async def run():
            with patch.object(client, "_get_client", return_value=(fake_client, cfg)):
                return await client.chat_completion(
                    [{"role": "user", "content": "hi"}],
                    stream=False,
                    grammar="root ::= x",
                )

        out = asyncio.run(run())
        self.assertEqual(out, "thought")
        _, kwargs = fake_client.post.await_args
        self.assertEqual(kwargs["json"]["grammar"], "root ::= x")
        self.assertEqual(kwargs["json"]["top_p"], 0.9)

    def test_non_stream_redacts_external(self):
        resp = FakeResponse({"choices": [{"message": {"content": "ok"}}]})
        fake_client = MagicMock()
        fake_client.post = AsyncMock(return_value=resp)
        cfg = self._config(base_url="https://api.example.com")
        import asyncio

        async def run():
            with patch.object(client, "_get_client", return_value=(fake_client, cfg)):
                return await client.chat_completion(
                    [{"role": "user", "content": "Bearer abcdefghijklmnopqrstuvwxyz"}],
                    stream=False,
                )

        asyncio.run(run())
        _, kwargs = fake_client.post.await_args
        self.assertNotIn("abcdefghijklmnopqrstuvwxyz", str(kwargs["json"]["messages"]))

    def test_stream_tokens_with_usage_and_collector(self):
        lines = [
            'data: {"model": "stream-model", "choices": [{"delta": {"content": "he"}}]}',
            'data: {"choices": [{"delta": {"content": "llo"}}]}',
            "not-data",
            "data: not-json",
            'data: {"usage": {"prompt_tokens": 2, "completion_tokens": 2, "total_tokens": 4}}',
            "data: [DONE]",
        ]
        resp = FakeResponse(lines=lines)
        fake_client = MagicMock()
        fake_client.base_url = "http://llm:8080"
        fake_client.stream = MagicMock(return_value=FakeStreamContext(resp))
        cfg = self._config()
        with patch.object(client, "_get_client", return_value=(fake_client, cfg)):
            import asyncio

            async def run():
                with client.bind_turn_stats() as collector:
                    stream = await client.chat_completion(
                        [{"role": "user", "content": "hi"}]
                    )
                    text = "".join([part async for part in stream])
                    return text, collector

            text, collector = asyncio.run(run())
        self.assertEqual(text, "hello")
        self.assertEqual(collector.completion_tokens, 2)
        snap = collector.snapshot(elapsed_ms=10.0)
        self.assertEqual(snap["model"], "stream-model")
        # stream_options injected for local collector
        _, kwargs = fake_client.stream.call_args
        self.assertIn("stream_options", kwargs["json"])

    def test_stream_tokens_external_and_estimate_without_usage(self):
        lines = ['data: {"choices": [{"delta": {"content": "abcd"}}]}', "data: [DONE]"]
        resp = FakeResponse(lines=lines)
        fake_client = MagicMock()
        fake_client.base_url = "https://api.example.com"
        fake_client.stream = MagicMock(return_value=FakeStreamContext(resp))
        cfg = self._config(base_url="https://api.example.com")
        with patch.object(client, "_get_client", return_value=(fake_client, cfg)):
            import asyncio

            async def run():
                with client.bind_turn_stats() as collector:
                    stream = await client.chat_completion(
                        [{"role": "user", "content": "hi"}]
                    )
                    _ = [part async for part in stream]
                    return collector

            collector = asyncio.run(run())
        self.assertTrue(collector.estimated)
        self.assertEqual(collector.completion_tokens, 1)
        _, kwargs = fake_client.stream.call_args
        self.assertNotIn("stream_options", kwargs["json"])


class HealthAndModelsTest(ConfigIsolation):
    def test_check_health_local_and_fallback(self):
        class Resp:
            def __init__(self, code):
                self.status_code = code

        fake_client = MagicMock()
        fake_client.get = AsyncMock(side_effect=[RuntimeError("down"), Resp(200)])
        import asyncio

        with patch.object(
            client,
            "_get_client",
            return_value=(
                fake_client,
                {"id": "local", "models_path": "/v1/models"},
            ),
        ):
            self.assertTrue(asyncio.run(client.check_health()))

        fake_client2 = MagicMock()
        fake_client2.get = AsyncMock(return_value=Resp(500))
        with patch.object(
            client,
            "_get_client",
            return_value=(fake_client2, {"id": "provider:x", "models_path": "/m"}),
        ):
            self.assertFalse(asyncio.run(client.check_health()))

        with patch.object(client, "_get_client", side_effect=RuntimeError("boom")):
            self.assertFalse(asyncio.run(client.check_health()))

    def test_list_models(self):
        resp = FakeResponse({"data": [{"id": "m"}]})
        fake_client = MagicMock()
        fake_client.get = AsyncMock(return_value=resp)
        import asyncio

        with patch.object(
            client, "_get_client", return_value=(fake_client, {"models_path": "/m"})
        ):
            self.assertEqual(asyncio.run(client.list_models()), [{"id": "m"}])

        resp_bad = FakeResponse({})
        resp_bad.status_code = 404
        fake_client.get = AsyncMock(return_value=resp_bad)
        with patch.object(
            client, "_get_client", return_value=(fake_client, {"models_path": "/m"})
        ):
            self.assertIsNone(asyncio.run(client.list_models()))

        with patch.object(client, "_get_client", side_effect=ValueError("bad")):
            self.assertIsNone(asyncio.run(client.list_models()))
        with patch.object(client, "_get_client", side_effect=RuntimeError("bad")):
            self.assertIsNone(asyncio.run(client.list_models()))


if __name__ == "__main__":
    unittest.main()
