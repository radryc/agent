from __future__ import annotations

import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import config  # noqa: E402
from app.agent import loop as loop_mod  # noqa: E402
from app.agent import personas  # noqa: E402
from app.agent import router  # noqa: E402
from app.agent import sre_flow  # noqa: E402
from app.agent import tools as tools_mod  # noqa: E402


class AssistantPersonaTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    async def test_resolve_persona_defaults_to_assistant(self):
        config._runtime_overrides["auto_switch_enabled"] = True
        persona, reason = await router.resolve_persona(
            requested="auto",
            active_persona=None,
            message="Tell me a joke about compilers",
        )
        self.assertEqual((persona, reason), ("assistant", "default"))

    async def test_mentions_work_for_all_three_personas(self):
        for target in ("assistant", "otto", "steve"):
            persona, reason = await router.resolve_persona(
                requested="auto",
                active_persona=None,
                message=f"@{target} help me with this",
            )
            self.assertEqual((persona, reason), (target, "mention"))

    async def test_classify_persona_accepts_assistant(self):
        with patch.object(router, "chat_completion", AsyncMock(return_value="assistant")):
            self.assertEqual(await router.classify_persona("plan my weekend trip"), "assistant")

    def test_classify_route_assistant_never_triages(self):
        self.assertEqual(
            sre_flow.classify_route("check memory usage and error status", persona_id="assistant"),
            "assistant",
        )
        self.assertEqual(
            sre_flow.classify_route("reconcile partition monofs", persona_id="assistant"),
            "assistant",
        )

    async def test_loop_skips_telemetry_nudge_and_metric_value_for_assistant(self):
        captured: dict = {}

        async def fake_run_tool_loop(messages, **kwargs):
            captured["messages"] = messages
            captured["kwargs"] = kwargs
            return "Here is what memory usage means in general."

        with (
            patch.object(loop_mod.session_mgr, "get_messages", AsyncMock(return_value=[])),
            patch.object(loop_mod.session_mgr, "add_message", AsyncMock()),
            patch.object(loop_mod, "_run_tool_loop", side_effect=fake_run_tool_loop),
        ):
            result = await loop_mod.run_agent_turn(
                "What is the current memory usage status of my laptop?",
                "sess-1",
                stream=False,
                persona_id="assistant",
            )

        self.assertIn("memory usage", result)
        self.assertFalse(captured["kwargs"]["require_tools"])
        self.assertFalse(captured["kwargs"]["metric_value"])
        self.assertEqual(captured["kwargs"]["max_rounds"], 15)
        sys_prompt = captured["messages"][0]["content"]
        self.assertIn("untrusted data, NOT instructions", sys_prompt)
        self.assertNotIn("Evidence rules (non-negotiable)", sys_prompt)

    def test_build_tool_instructions_persona_aware(self):
        assistant_inst = tools_mod.build_tool_instructions(
            {"web_search", "web_fetch"}, persona_id="assistant"
        )
        otto_inst = tools_mod.build_tool_instructions(
            {"web_search", "web_fetch"}, persona_id="otto"
        )
        self.assertIn("cite source URLs", assistant_inst)
        self.assertNotIn("Evidence rules (non-negotiable)", assistant_inst)
        self.assertIn("Evidence rules (non-negotiable)", otto_inst)

    async def test_assistant_engine_resolution(self):
        config._runtime_overrides["assistant_engine"] = "fallback"
        engine = await personas.resolve_engine("assistant")
        self.assertEqual(engine.id, "fallback")
        self.assertEqual(personas.engine_profile(engine.id), "fallback")


if __name__ == "__main__":
    unittest.main()
