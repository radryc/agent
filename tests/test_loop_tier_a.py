"""Tier A coverage for app.agent.loop."""

import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import loop  # noqa: E402


class TextHelpersTest(unittest.TestCase):
    def test_help_text(self):
        self.assertIn("Software Steve", loop._help_text("steve"))
        self.assertIn("Strata developer helper", loop._help_text("otto"))
        self.assertIn("Strata developer helper", loop._help_text("unknown"))

    def test_tool_status_text(self):
        self.assertEqual(
            loop._tool_status_text("guardian_overview", {}), "Querying Guardian dashboard..."
        )
        self.assertEqual(
            loop._tool_status_text("web_search", {"query": "x"}),
            "Searching the web...",
        )
        self.assertEqual(
            loop._tool_status_text("web_fetch", {"url": "http://x"}),
            "Fetching page...",
        )
        self.assertEqual(
            loop._tool_status_text("generate_image", {}),
            "Generating image...",
        )
        self.assertEqual(
            loop._tool_status_text("generate_image_gemini", {}),
            "Generating image...",
        )
        self.assertEqual(
            loop._tool_status_text("unknown_tool", {}), "Running tool: unknown_tool..."
        )

    def test_coerce_dsml_value(self):
        self.assertIs(loop._coerce_dsml_value(" true "), True)
        self.assertIs(loop._coerce_dsml_value("false"), False)
        self.assertIsNone(loop._coerce_dsml_value("null"))
        self.assertEqual(loop._coerce_dsml_value("5"), 5)
        self.assertEqual(loop._coerce_dsml_value("1.5"), 1.5)
        self.assertEqual(loop._coerce_dsml_value("text"), "text")

    def test_extract_tool_calls_edge_cases(self):
        text = (
            '{"tool": "a", "args": "notadict", "extra": 1}\n'
            '{"tool": "b", "args": {}}\n'
            "not a call"
        )
        calls = loop._extract_tool_calls(text)
        self.assertEqual(calls[0]["tool"], "a")
        self.assertEqual(calls[0]["args"], {"extra": 1})
        self.assertEqual(loop._extract_tool_call(text)["tool"], "a")
        self.assertIsNone(loop._extract_tool_call("nothing"))

    def test_extract_dsml_skips_empty_name(self):
        self.assertEqual(loop._extract_dsml_tool_calls("<x>none</x>"), [])

    def test_strip_tool_calls_dsml_leftovers(self):
        text = (
            'Done <｜｜DSML｜｜ calls> more </｜｜DSML｜｜ calls>'
        )
        self.assertEqual(loop._strip_tool_calls(text), "Done  more")

    def test_text_chunks(self):
        self.assertEqual(loop._text_chunks(""), [])
        self.assertEqual("".join(loop._text_chunks("hello world")), "hello world")
        long = "word " * 40
        chunks = loop._text_chunks(long, size=10)
        self.assertEqual("".join(chunks), long)
        # No space after the boundary chunk still makes progress.
        chunks = loop._text_chunks("x" * 25, size=10)
        self.assertEqual("".join(chunks), "x" * 25)

    def test_metric_first_name(self):
        self.assertEqual(
            loop._first_metric_name(
                [("doctor_metrics_names", '{"metric_names": ["cpu"]}')]
            ),
            "cpu",
        )
        self.assertEqual(
            loop._first_metric_name([("other", "{}"), ("doctor_metrics_names", "bad")]),
            "",
        )
        self.assertEqual(
            loop._first_metric_name(
                [("doctor_metrics_names", '{"metric_names": []}')]
            ),
            "",
        )

    def test_should_escalate(self):
        with patch.object(loop, "_can_escalate", return_value=False):
            self.assertFalse(loop._should_escalate("local", 99, force=True))
        with patch.object(loop, "_can_escalate", return_value=True), patch.object(
            loop, "hybrid_after_rounds", return_value=3
        ):
            self.assertFalse(loop._should_escalate("local", 1))
            self.assertTrue(loop._should_escalate("local", 3))
            self.assertTrue(loop._should_escalate("local", 1, force=True))


class GrammarTest(unittest.IsolatedAsyncioTestCase):
    def test_tool_grammar_gating(self):
        with patch.object(loop, "runtime_bool", return_value=False):
            self.assertIsNone(loop._tool_grammar("local"))
        with patch.object(loop, "runtime_bool", return_value=True), patch.object(
            loop, "profile_supports_grammar", return_value=False
        ):
            self.assertIsNone(loop._tool_grammar("external"))
        with patch.object(loop, "runtime_bool", return_value=True), patch.object(
            loop, "profile_supports_grammar", return_value=True
        ), patch.object(loop, "get_runtime", return_value=""), patch.object(
            loop, "tool_call_grammar", return_value="G"
        ):
            self.assertEqual(loop._tool_grammar("local"), "G")

    def test_can_escalate(self):
        with patch.object(loop, "hybrid_enabled", return_value=False):
            self.assertFalse(loop._can_escalate("local"))
        with patch.object(loop, "hybrid_enabled", return_value=True), patch.object(
            loop, "fallback_ready", return_value=False
        ):
            self.assertFalse(loop._can_escalate("local"))
        with patch.object(loop, "hybrid_enabled", return_value=True), patch.object(
            loop, "fallback_ready", return_value=True
        ):
            self.assertTrue(loop._can_escalate("local"))
            self.assertFalse(loop._can_escalate("external"))

    async def test_model_round_tool_call_passthrough(self):
        with patch.object(
            loop,
            "chat_completion",
            AsyncMock(return_value='{"tool": "a", "args": {}}'),
        ), patch.object(loop, "_tool_grammar", return_value="G"), patch.object(
            loop, "_constrained_chat", AsyncMock()
        ) as constrained:
            out = await loop._model_round([], "local")
        self.assertIn('"tool"', out)
        constrained.assert_not_awaited()

    async def test_model_round_malformed_retries_with_grammar(self):
        with patch.object(
            loop, "chat_completion", AsyncMock(return_value='{"tool": "a"')
        ), patch.object(loop, "_tool_grammar", return_value="G"), patch.object(
            loop, "_constrained_chat", AsyncMock(return_value="fixed")
        ) as constrained, patch.object(
            loop, "looks_like_tool_attempt", return_value=True
        ):
            out = await loop._model_round([], "local")
        self.assertEqual(out, "fixed")
        constrained.assert_awaited_once()

    async def test_model_round_force_grammar(self):
        with patch.object(loop, "_constrained_chat", AsyncMock(return_value="forced")) as constrained:
            out = await loop._model_round([], "local", grammar="G", force_grammar=True)
        self.assertEqual(out, "forced")
        constrained.assert_awaited_once()

    async def test_constrained_chat_fallback(self):
        import httpx

        request = httpx.Request("POST", "http://x")
        response = httpx.Response(
            400, request=request, content=httpx.ByteStream(b""), headers={}
        )
        error = httpx.HTTPStatusError("bad", request=request, response=response)
        with patch.object(
            loop,
            "chat_completion",
            AsyncMock(side_effect=[error, "plain"]),
        ):
            out = await loop._constrained_chat([], "local", "G")
        self.assertEqual(out, "plain")

    async def test_constrained_chat_reraises_other_status(self):
        import httpx

        request = httpx.Request("POST", "http://x")
        response = httpx.Response(500, request=request)
        error = httpx.HTTPStatusError("bad", request=request, response=response)
        with patch.object(loop, "chat_completion", AsyncMock(side_effect=error)):
            with self.assertRaises(httpx.HTTPStatusError):
                await loop._constrained_chat([], "local", "G")


class ToolLoopEscalationTest(unittest.IsolatedAsyncioTestCase):
    async def test_escalates_after_round_budget(self):
        responses = ['{"tool": "a", "args": {}}', "final answer"]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=2
        ), patch.object(loop, "_should_escalate", side_effect=[False, True]), patch.object(
            loop, "_escalation_note", return_value="NOTE "
        ), patch.object(loop, "execute_tool", AsyncMock(return_value="res")):
            out = await loop._run_tool_loop([], profile="local")
        self.assertEqual(out, "NOTE final answer")

    async def test_unparseable_tool_call_escalates_then_answers(self):
        responses = ['{"tool": broken', "recovered"]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=3
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "looks_like_tool_attempt", side_effect=[True, False]
        ), patch.object(loop, "_can_escalate", return_value=True), patch.object(
            loop, "_escalation_note", return_value="ESC "
        ), patch.object(loop, "_tool_grammar", return_value=None):
            out = await loop._run_tool_loop([], profile="local")
        self.assertEqual(out, "ESC recovered")

    async def test_max_rounds_final_completion(self):
        with patch.object(
            loop, "chat_completion", AsyncMock(return_value='{"tool": "a", "args": {}}')
        ), patch.object(loop, "max_tool_rounds", return_value=1), patch.object(
            loop, "execute_tool", AsyncMock(return_value="res")
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "_escalation_note", return_value=""
        ):
            out = await loop._run_tool_loop([], profile="local")
        self.assertEqual(out, '{"tool": "a", "args": {}}')


class StreamLoopTest(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, gen):
        return [chunk async for chunk in gen]

    async def test_streams_final_answer_and_persists(self):
        with patch.object(
            loop, "chat_completion", AsyncMock(return_value="final answer")
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ) as add, patch.object(loop, "get_active_turn_stats", return_value=None):
            chunks = await self._collect(
                loop._stream_tool_loop([], "s", profile="local")
            )
        self.assertEqual("".join(chunks), "final answer")
        add.assert_awaited()

    async def test_streams_empty_answer(self):
        with patch.object(loop, "chat_completion", AsyncMock(return_value="")), patch.object(
            loop, "_should_escalate", return_value=False
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()) as add:
            chunks = await self._collect(loop._stream_tool_loop([], "s"))
        self.assertEqual(chunks, [])
        add.assert_not_awaited()

    async def test_escalation_note_is_yielded(self):
        responses = ['{"tool": "a", "args": {}}', "answer"]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=2
        ), patch.object(loop, "_should_escalate", side_effect=[False, True]), patch.object(
            loop, "_escalation_note", return_value="ESC"
        ), patch.object(loop, "execute_tool", AsyncMock(return_value="res")), patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ), patch.object(loop, "get_active_turn_stats", return_value=None):
            chunks = await self._collect(loop._stream_tool_loop([], "s", profile="local"))
        self.assertIn("ESC", chunks)

    async def test_unparseable_tool_call_escalates(self):
        responses = ['{"tool": broken', "recovered"]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=3
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "looks_like_tool_attempt", side_effect=[True, False]
        ), patch.object(loop, "_can_escalate", return_value=True), patch.object(
            loop, "_escalation_note", return_value="ESC "
        ), patch.object(loop, "_tool_grammar", return_value=None), patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ), patch.object(loop, "get_active_turn_stats", return_value=None):
            chunks = await self._collect(loop._stream_tool_loop([], "s", profile="local"))
        self.assertIn("ESC ", chunks)
        self.assertIn("recovered", chunks)

    async def test_nudge_then_tool_call(self):
        responses = ["I think it is fine.", '{"tool": "a", "args": {}}', "done"]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=5
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "looks_like_tool_attempt", return_value=False
        ), patch.object(loop, "execute_tool", AsyncMock(return_value="res")), patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ), patch.object(loop, "get_active_turn_stats", return_value=None):
            chunks = await self._collect(
                loop._stream_tool_loop([], "s", profile="local", require_tools=True)
            )
        self.assertIn("done", chunks)
        self.assertTrue(any("*Running tool" in c or "tool" in c for c in chunks))

    async def test_tool_round_tracks_stats_and_status(self):
        responses = ['{"tool": "guardian_overview", "args": {}}', "done"]
        collector = loop.get_active_turn_stats()
        stats = type(
            "Stats",
            (),
            {
                "rounds": 0,
                "tool_calls": 0,
                "ensure_fallback_from_text": lambda self, _t: None,
                "snapshot": lambda self: {"rounds": self.rounds},
            },
        )()

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=4
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "execute_tool", AsyncMock(return_value="res")
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()), patch.object(
            loop, "get_active_turn_stats", return_value=stats
        ):
            chunks = await self._collect(loop._stream_tool_loop([], "s"))
        self.assertEqual(stats.rounds, 2)
        self.assertEqual(stats.tool_calls, 1)
        self.assertTrue(any("Querying Guardian dashboard" in c for c in chunks))

    async def test_metric_auto_query_and_nudge(self):
        responses = [
            '{"tool": "doctor_metrics_names", "args": {}}',
            '{"tool": "doctor_metrics_names", "args": {}}',
            "done",
        ]

        async def fake_chat(*_args, **_kwargs):
            return responses.pop(0)

        async def fake_exec(name, args, allowed=None):
            if name == "doctor_metrics_names":
                return '{"metric_names": ["cpu_total"]}'
            return "value"

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=5
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "execute_tool", side_effect=fake_exec
        ) as execute, patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ), patch.object(loop, "get_active_turn_stats", return_value=None):
            chunks = await self._collect(
                loop._stream_tool_loop(
                    [],
                    "s",
                    metric_value=True,
                    partition_hint="monofs",
                )
            )
        executed = [c.args[0] for c in execute.await_args_list]
        self.assertIn("doctor_metrics_query", executed)
        self.assertEqual("".join(chunks).endswith("done"), True)

        responses = [
            '{"tool": "doctor_metrics_names", "args": {}}',
            '{"tool": "doctor_metrics_names", "args": {}}',
            "done",
        ]

        async def empty_catalog(name, args, allowed=None):
            if name == "doctor_metrics_names":
                return '{"metric_names": []}'
            return "value"

        with patch.object(loop, "chat_completion", fake_chat), patch.object(
            loop, "max_tool_rounds", return_value=5
        ), patch.object(loop, "_should_escalate", return_value=False), patch.object(
            loop, "execute_tool", side_effect=empty_catalog
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()), patch.object(
            loop, "get_active_turn_stats", return_value=None
        ):
            chunks = await self._collect(
                loop._stream_tool_loop([], "s", metric_value=True)
            )
        self.assertIn("done", chunks)

    async def test_max_rounds_stream_final_completion(self):
        stats = type(
            "Stats",
            (),
            {
                "rounds": 0,
                "tool_calls": 0,
                "ensure_fallback_from_text": lambda self, _t: None,
                "snapshot": lambda self: {},
            },
        )()
        with patch.object(
            loop, "chat_completion", AsyncMock(return_value='{"tool": "a", "args": {}}')
        ), patch.object(loop, "max_tool_rounds", return_value=1), patch.object(
            loop, "_should_escalate", return_value=False
        ), patch.object(loop, "execute_tool", AsyncMock(return_value="res")), patch.object(
            loop.session_mgr, "add_message", AsyncMock()
        ) as add, patch.object(loop, "get_active_turn_stats", return_value=stats):
            chunks = await self._collect(loop._stream_tool_loop([], "s"))
        self.assertEqual(chunks[-1], '{"tool": "a", "args": {}}')
        add.assert_awaited()


class RunAgentTurnTest(unittest.IsolatedAsyncioTestCase):
    async def test_help_stream_and_non_stream(self):
        with patch.object(loop.session_mgr, "add_message", AsyncMock()) as add:
            text = await loop.run_agent_turn(
                "/help", "s", stream=False, persona_id="steve"
            )
            self.assertIn("Software Steve", text)
            self.assertEqual(add.await_count, 2)

        with patch.object(loop.session_mgr, "add_message", AsyncMock()):
            gen = await loop.run_agent_turn("/help", "s", stream=True)
            chunks = [c async for c in gen]
        self.assertIn("Strata developer helper", "".join(chunks))

    async def test_non_stream_turn(self):
        stats = type(
            "Stats",
            (),
            {
                "ensure_fallback_from_text": lambda self, _t: None,
                "snapshot": lambda self: {"k": 1},
            },
        )()
        with patch.object(
            loop.session_mgr, "get_messages", AsyncMock(return_value=[])
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()) as add, patch.object(
            loop, "_run_tool_loop", AsyncMock(return_value="answer")
        ), patch.object(loop, "get_active_turn_stats", return_value=stats), patch.object(
            loop, "build_tool_instructions", return_value="TOOLS"
        ):
            out = await loop.run_agent_turn(
                "show the cpu value", "s", stream=False, persona_id="otto"
            )
        self.assertEqual(out, "answer")
        assistant = [c for c in add.await_args_list if c.args[1] == "assistant"]
        self.assertEqual(assistant[0].kwargs["metadata"], {"stats": {"k": 1}})

    async def test_non_stream_turn_without_stats(self):
        with patch.object(
            loop.session_mgr, "get_messages", AsyncMock(return_value=[])
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()) as add, patch.object(
            loop, "_run_tool_loop", AsyncMock(return_value="answer")
        ), patch.object(loop, "get_active_turn_stats", return_value=None):
            out = await loop.run_agent_turn("hello", "s", stream=False)
        self.assertEqual(out, "answer")
        assistant = [c for c in add.await_args_list if c.args[1] == "assistant"]
        self.assertIsNone(assistant[0].kwargs["metadata"])

    async def test_stream_turn_returns_generator(self):
        with patch.object(
            loop.session_mgr, "get_messages", AsyncMock(return_value=[])
        ), patch.object(loop.session_mgr, "add_message", AsyncMock()), patch.object(
            loop, "_stream_tool_loop"
        ) as stream_loop:
            async def fake_gen(*_args, **_kwargs):
                yield "chunk"

            stream_loop.return_value = fake_gen()
            gen = await loop.run_agent_turn("hello", "s", stream=True)
            chunks = [c async for c in gen]
        self.assertEqual(chunks, ["chunk"])

    async def test_ensure_session(self):
        with patch.object(
            loop.session_mgr, "get_session", AsyncMock(return_value={"id": "s1"})
        ):
            self.assertEqual(await loop.ensure_session("s1"), "s1")
        with patch.object(
            loop.session_mgr, "get_session", AsyncMock(return_value=None)
        ), patch.object(
            loop.session_mgr, "create_session", AsyncMock(return_value={"id": "new"})
        ):
            self.assertEqual(await loop.ensure_session("gone"), "new")
        with patch.object(
            loop.session_mgr, "create_session", AsyncMock(return_value={"id": "new"})
        ):
            self.assertEqual(await loop.ensure_session(None), "new")


if __name__ == "__main__":
    unittest.main()
