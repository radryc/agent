import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import specialists  # noqa: E402
from app.agent.reports import ToolExecution  # noqa: E402


class FirstMetricNameTest(unittest.TestCase):
    def test_first_metric_name(self):
        self.assertEqual(specialists._first_metric_name([]), "")
        self.assertEqual(
            specialists._first_metric_name(
                [ToolExecution("doctor_logs_search", result="{}")]
            ),
            "",
        )
        self.assertEqual(
            specialists._first_metric_name(
                [ToolExecution("doctor_metrics_names", result="bad json")]
            ),
            "",
        )
        self.assertEqual(
            specialists._first_metric_name(
                [ToolExecution("doctor_metrics_names", result='["not", "dict"]')]
            ),
            "",
        )
        self.assertEqual(
            specialists._first_metric_name(
                [
                    ToolExecution(
                        "doctor_metrics_names",
                        result=json.dumps({"metric_names": ["m1", "m2"]}),
                    )
                ]
            ),
            "m1",
        )
        self.assertEqual(
            specialists._first_metric_name(
                [
                    ToolExecution(
                        "doctor_metrics_labels",
                        result=json.dumps({"labels": ["svc"]}),
                    )
                ]
            ),
            '{__name__=~"svc.*"}',
        )


class EmitAndMessagesTest(unittest.IsolatedAsyncioTestCase):
    async def test_emit_step(self):
        events = []

        async def collect(payload):
            events.append(payload)

        await specialists.emit_step(None, "a", "t", "started")
        await specialists.emit_step(
            collect,
            "telemetry_hound",
            "t",
            "tool_call",
            tool="x",
            tool_args={"a": 1},
            summary="s" * 700,
        )
        self.assertEqual(events[0]["agent_name"], "TelemetryHound")
        self.assertEqual(events[0]["tool"], "x")
        self.assertEqual(events[0]["tool_args"], {"a": 1})
        self.assertEqual(len(events[0]["summary"]), 600)
        self.assertIn("ts", events[0])

        async def broken(payload):
            raise RuntimeError("dead socket")

        await specialists.emit_step(broken, "x", "t", "started")

    def test_build_messages(self):
        messages = specialists._build_messages("SYS", None, "USER", "CTX")
        self.assertIn("SYS", messages[0]["content"])
        self.assertIn("CTX", messages[0]["content"])
        self.assertEqual(messages[1], {"role": "user", "content": "USER"})
        empty = specialists._build_messages("SYS", None, "USER", "")
        self.assertNotIn("Conversation context", empty[0]["content"])


class RunSpecialistTest(unittest.IsolatedAsyncioTestCase):
    def _patch_rounds(self, responses):
        return patch.object(
            specialists.loop_mod,
            "_model_round",
            new=AsyncMock(side_effect=list(responses)),
        )

    async def test_simple_conversational_round(self):
        with self._patch_rounds(["plain answer"]):
            result = await specialists.run_specialist(
                agent_id="telemetry_hound",
                system_prompt="sys",
                allowed=None,
                user_message="hi",
                require_tools=False,
            )
        self.assertEqual(result.text, "plain answer")
        self.assertEqual(result.called_tools, [])
        self.assertEqual(result.tool_results, [])

    async def test_nudge_then_tool_and_assistant_prose(self):
        responses = [
            "no tools yet",
            'assistant prose\n{"tool": "doctor_logs_search", "args": {"partition": "p"}}',
            "final answer",
        ]
        with (
            self._patch_rounds(responses),
            patch.object(
                specialists, "execute_tool", AsyncMock(return_value="log result")
            ) as execute,
            patch.object(specialists.loop_mod, "_should_escalate", return_value=False),
        ):
            result = await specialists.run_specialist(
                agent_id="telemetry_hound",
                system_prompt="sys",
                allowed=None,
                user_message="find logs",
                max_rounds=3,
            )
        self.assertEqual(result.text, "final answer")
        self.assertEqual(result.called_tools, ["doctor_logs_search"])
        execute.assert_awaited_once()
        self.assertEqual(result.executions[0].result, "log result")

    async def test_tool_args_not_dict(self):
        responses = [
            '{"tool": "doctor_logs_search", "args": "bad"}',
            "done",
        ]
        with self._patch_rounds(responses), patch.object(
            specialists, "execute_tool", AsyncMock(return_value="ok")
        ) as execute:
            result = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u", max_rounds=2
            )
        self.assertEqual(result.executions[0].args, {})
        execute.assert_awaited_once()

    async def test_metric_value_automatic_followup(self):
        responses = [
            json.dumps(
                {
                    "tool": "doctor_metrics_names",
                    "args": {"partition": "p"},
                }
            ),
            "reported",
        ]
        names_result = json.dumps({"metric_names": ["p_requests_total"]})
        with (
            self._patch_rounds(responses),
            patch.object(
                specialists, "execute_tool", AsyncMock(return_value=names_result)
            ) as execute,
            patch.object(
                specialists, "metric_catalog_followup_required", return_value=True
            ),
        ):
            result = await specialists.run_specialist(
                agent_id="t",
                system_prompt="s",
                allowed=None,
                user_message="what is the value?",
                metric_value=True,
                partition_hint="p",
                max_rounds=3,
            )
        self.assertEqual(result.text, "reported")
        self.assertEqual(len(result.executions), 2)
        self.assertEqual(result.executions[1].name, "doctor_metrics_query")
        self.assertIn('guardian_partition="p"', result.executions[1].args["promql"])
        self.assertEqual(execute.await_count, 2)

    async def test_loop_exhausted_and_no_text_fallback(self):
        # Always returns tool calls: loop exhausts, then chat_completion synthesizes.
        responses = [
            '{"tool": "doctor_logs_search", "args": {}}',
            '{"tool": "doctor_logs_search", "args": {}}',
        ]
        with (
            self._patch_rounds(responses),
            patch.object(specialists, "execute_tool", AsyncMock(return_value="ok")),
            patch.object(
                specialists.loop_mod,
                "chat_completion",
                AsyncMock(return_value="synthesized"),
            ),
        ):
            result = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u", max_rounds=2
            )
        self.assertEqual(result.text, "synthesized")

        # No calls, empty text -> second chat_completion call fills it in.
        with (
            self._patch_rounds([""]),
            patch.object(
                specialists.loop_mod,
                "chat_completion",
                AsyncMock(return_value="filled"),
            ),
        ):
            result2 = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u", max_rounds=1
            )
        self.assertEqual(result2.text, "filled")

    async def test_zero_fabrication_guard(self):
        with (
            self._patch_rounds(["made up answer"]),
            patch.object(
                specialists, "zero_fabrication_ok", return_value=(False, "fabricated")
            ),
        ):
            result = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u", max_rounds=1
            )
        self.assertIn("No data was returned", result.text)
        self.assertIn("fabricated", result.errors)

    async def test_escalation_and_exception(self):
        with (
            self._patch_rounds(["answer"]),
            patch.object(
                specialists.loop_mod, "_should_escalate", return_value=True
            ),
        ):
            result = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u", max_rounds=1
            )
        self.assertEqual(result.profile, "fallback")

        with patch.object(
            specialists.loop_mod,
            "_model_round",
            new=AsyncMock(side_effect=RuntimeError("model down")),
        ):
            failed = await specialists.run_specialist(
                agent_id="t", system_prompt="s", allowed=None, user_message="u"
            )
        self.assertIn("model down", failed.errors)


if __name__ == "__main__":
    unittest.main()
