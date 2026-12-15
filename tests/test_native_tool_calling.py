from __future__ import annotations

import json
import os
import sys
import unittest
from unittest.mock import AsyncMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app.agent import loop as loop_mod  # noqa: E402
from app.agent import tools as tools_mod  # noqa: E402


class NativeToolCallingTest(unittest.IsolatedAsyncioTestCase):
    def test_skill_to_openai_tool_schema(self):
        skill = tools_mod.get_skill("web_search")
        self.assertIsNotNone(skill)
        schema = skill.to_openai_tool()
        self.assertEqual(schema["type"], "function")
        self.assertEqual(schema["function"]["name"], "web_search")
        params = schema["function"]["parameters"]
        self.assertEqual(params["type"], "object")
        self.assertIn("query", params["properties"])

    async def test_multi_round_native_tool_calls(self):
        responses = [
            (
                "",
                [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "calculate",
                            "arguments": json.dumps({"expression": "6 * 7"}),
                        },
                    }
                ],
            ),
            ("The answer is 42.", []),
        ]
        mock_call = AsyncMock(side_effect=responses)

        messages = [
            {"role": "system", "content": "You are Assistant."},
            {"role": "user", "content": "What is 6 * 7?"},
        ]

        with (
            patch.object(loop_mod, "profile_supports_native_tools", return_value=True),
            patch.object(loop_mod, "chat_completion_with_tools", mock_call),
        ):
            out = await loop_mod._run_tool_loop(
                messages,
                profile="provider:mock",
                allowed={"calculate"},
                require_tools=False,
                max_rounds=5,
            )

        self.assertEqual(out, "The answer is 42.")
        self.assertEqual(mock_call.await_count, 2)
        # Verify tool message was appended with call_1 and result "42"
        tool_msgs = [m for m in messages if m.get("role") == "tool"]
        self.assertEqual(len(tool_msgs), 1)
        self.assertEqual(tool_msgs[0]["tool_call_id"], "call_1")
        self.assertEqual(tool_msgs[0]["content"], "42")


if __name__ == "__main__":
    unittest.main()
