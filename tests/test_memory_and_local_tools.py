from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import config  # noqa: E402
from app.agent import local_tools, memory, session, tools  # noqa: E402
from app.agent.turn_context import TurnContext, bind_turn_context  # noqa: E402


class MemoryAndLocalToolsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_overrides = dict(config._runtime_overrides)
        self._saved_db = config.settings.database_url
        self._tmp = tempfile.TemporaryDirectory()
        db_path = Path(self._tmp.name) / "mem.db"
        config.settings.database_url = f"sqlite+aiosqlite:///{db_path}"
        await session.init_db()
        self._workdir = Path(self._tmp.name) / "work"
        self._workdir.mkdir()
        config._runtime_overrides["assistant_workdir"] = str(self._workdir)

    async def asyncTearDown(self):
        await session.close_db()
        config.settings.database_url = self._saved_db
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved_overrides)
        self._tmp.cleanup()

    async def test_memory_crud_and_untrusted_web_flag(self):
        with bind_turn_context(TurnContext(session_id="s1", saw_untrusted_web=True)):
            res = json.loads(
                await tools.execute_tool(
                    "memory_save",
                    {"content": "User prefers concise Rust examples", "category": "preference", "key": "lang", "pinned": True},
                )
            )
        self.assertTrue(res["saved"])
        self.assertTrue(res["memory"]["from_untrusted_web"])
        mem_id = res["memory"]["id"]

        found = json.loads(await tools.execute_tool("memory_search", {"query": "Rust"}))
        self.assertEqual(found["count"], 1)

        prompt = await memory.format_pinned_memories_prompt()
        self.assertIn("User Memory", prompt)
        self.assertIn("concise Rust examples", prompt)
        self.assertIn("(from web)", prompt)

        deleted = json.loads(await tools.execute_tool("memory_delete", {"memory_id": mem_id}))
        self.assertTrue(deleted["deleted"])

    async def test_pinned_memory_prompt_cap_20_items_1500_chars(self):
        for i in range(25):
            await memory.save_memory(f"Pinned fact number {i}: " + ("x" * 120), pinned=True)
        prompt = await memory.format_pinned_memories_prompt()
        self.assertLessEqual(len(prompt), memory.MAX_PINNED_CHARS + 10)
        self.assertLessEqual(prompt.count("\n- "), memory.MAX_PINNED_ITEMS)

    async def test_local_tools_reject_traversal_and_escaping_symlink(self):
        outside = Path(self._tmp.name) / "secret.txt"
        outside.write_text("top-secret", encoding="utf-8")
        link = self._workdir / "escape.txt"
        link.symlink_to(outside)

        res1 = await tools.execute_tool("local_read", {"path": "../secret.txt"})
        self.assertIn("escapes assistant_workdir", res1)

        res2 = await tools.execute_tool("local_read", {"path": "escape.txt"})
        self.assertIn("escapes assistant_workdir", res2)

        res3 = await tools.execute_tool(
            "local_edit",
            {"path": "../secret.txt", "old_str": "top", "new_str": "no", "confirm": True},
        )
        self.assertIn("escapes assistant_workdir", res3)

    async def test_local_read_write_edit_and_shell_exec_gates(self):
        # local_write requires confirm=True
        denied = await tools.execute_tool("local_write", {"path": "hello.txt", "content": "hi"})
        self.assertIn("mutates system state", denied)

        ok = await tools.execute_tool(
            "local_write", {"path": "hello.txt", "content": "hello world\n", "confirm": True}
        )
        self.assertIn("Wrote", ok)

        read_out = await tools.execute_tool("local_read", {"path": "hello.txt"})
        self.assertIn("1: hello world", read_out)

        edit_out = await tools.execute_tool(
            "local_edit",
            {"path": "hello.txt", "old_str": "world", "new_str": "strata", "confirm": True},
        )
        self.assertIn("Edited hello.txt", edit_out)

        # shell_exec requires confirm=True by default
        config._runtime_overrides["assistant_auto_approve_readonly_shell"] = False
        sh_denied = await tools.execute_tool("shell_exec", {"command": "pwd"})
        self.assertIn("Approval required", sh_denied)

        # Safe readonly allowlist works when enabled
        config._runtime_overrides["assistant_auto_approve_readonly_shell"] = True
        sh_ro = await tools.execute_tool("shell_exec", {"command": "pwd"})
        self.assertIn("exit_code=0", sh_ro)
        self.assertIn(str(self._workdir), sh_ro)

        # Mutating / piped command still requires confirm=True even with allowlist enabled
        sh_pipe = await tools.execute_tool("shell_exec", {"command": "pwd && touch bad"})
        self.assertIn("Approval required", sh_pipe)

        # Confirmed command executes
        sh_ok = await tools.execute_tool("shell_exec", {"command": "echo ok", "confirm": True})
        self.assertIn("exit_code=0", sh_ok)
        self.assertIn("ok", sh_ok)


if __name__ == "__main__":
    unittest.main()
