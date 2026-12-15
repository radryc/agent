from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backend"))

from app import config  # noqa: E402
from app.agent import loop as loop_mod  # noqa: E402
from app.agent import personas, session, skills_loader, subagents, tools  # noqa: E402
from app.agent.turn_context import TurnContext, bind_turn_context  # noqa: E402
from app.api.skills import router as skills_router  # noqa: E402

_test_app = FastAPI()
_test_app.include_router(skills_router)


class SubagentsAndSkillsTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self._saved_overrides = dict(config._runtime_overrides)
        self._saved_db = config.settings.database_url
        self._saved_auth = config.settings.agent_auth_required
        config.settings.agent_auth_required = False
        self._tmp = tempfile.TemporaryDirectory()
        self._db_path = Path(self._tmp.name) / "skills.db"
        config.settings.database_url = f"sqlite+aiosqlite:///{self._db_path}"
        await session.init_db()

        self._ro_skills = Path(self._tmp.name) / "ro_skills"
        self._rw_skills = Path(self._tmp.name) / "rw_skills"
        self._ro_skills.mkdir()
        self._rw_skills.mkdir()

        # Seed one read-only inline skill
        builtin = self._ro_skills / "builtin-demo"
        builtin.mkdir()
        (builtin / "SKILL.md").write_text(
            "---\nname: builtin-demo\ndescription: Read-only demo\nmode: inline\n---\n\n# Builtin\n",
            encoding="utf-8",
        )

        config._runtime_overrides["assistant_skills_dirs"] = f"{self._ro_skills},{self._rw_skills}"
        config._runtime_overrides["assistant_writable_skills_dir"] = str(self._rw_skills)
        config._runtime_overrides["skill_llm_overrides_json"] = ""
        skills_loader.reload_skills()

    async def asyncTearDown(self):
        await session.close_db()
        config.settings.database_url = self._saved_db
        config.settings.agent_auth_required = self._saved_auth
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved_overrides)
        skills_loader.reload_skills()
        self._tmp.cleanup()

    def test_frontmatter_modes_and_llm_override_precedence(self):
        raw = skills_loader.render_skill_markdown(
            name="custom-analyst",
            description="Custom persona agent",
            body="You analyze trends.",
            mode="persona",
            llm_profile="provider:claude",
            model="claude-sonnet-4",
            tools=["web_search", "web_fetch"],
        )
        skills_loader.write_skill_file("custom-analyst", raw)
        sk = skills_loader.get_skill_def("custom-analyst")
        self.assertIsNotNone(sk)
        self.assertEqual(sk.mode, "persona")
        self.assertEqual(sk.llm_profile, "provider:claude")
        self.assertEqual(sk.model, "claude-sonnet-4")

        # Persona is merged dynamically into personas.list_personas()
        self.assertTrue(personas.is_persona_id("custom-analyst"))

        # Runtime skill_llm_overrides_json wins over frontmatter
        config._runtime_overrides["skill_llm_overrides_json"] = json.dumps(
            {"custom-analyst": {"profile": "provider:gemini", "model": "gemini-2.5-flash"}}
        )
        skills_loader.reload_skills()
        sk2 = skills_loader.get_skill_def("custom-analyst")
        self.assertEqual(sk2.llm_profile, "provider:gemini")
        self.assertEqual(sk2.model, "gemini-2.5-flash")

    async def test_skill_write_slug_confinement_approval_and_hot_reload(self):
        # Approval required by default
        config._runtime_overrides["assistant_auto_approve_skill_write"] = False
        denied = await tools.execute_tool(
            "skill_write",
            {"name": "reviewer", "description": "Code reviewer", "body": "Review diffs."},
        )
        self.assertIn("mutates system state", denied)

        # Invalid slug rejected
        bad = await tools.execute_tool(
            "skill_write",
            {"name": "../escape", "description": "Bad", "body": "Bad", "confirm": True},
        )
        self.assertIn("Invalid", bad)

        # Confirmed write succeeds and hot-reloads immediately
        ok = json.loads(
            await tools.execute_tool(
                "skill_write",
                {
                    "name": "reviewer",
                    "description": "Independent reviewer",
                    "body": "Review code carefully.",
                    "mode": "subagent",
                    "tools": "local_read,local_grep",
                    "confirm": True,
                },
            )
        )
        self.assertTrue(ok["saved"])
        self.assertIsNotNone(skills_loader.get_skill_def("reviewer"))

    async def test_session_roster_and_lead_developer_reviewer_delegation(self):
        emitted: list[dict] = []

        async def sink(event: dict):
            emitted.append(event)

        parent_allowed = {
            "define_subagent",
            "spawn_subagent",
            "spawn_subagents",
            "local_read",
            "local_edit",
            "local_grep",
            "shell_exec",
        }

        with bind_turn_context(
            TurnContext(session_id="team-1", persona_id="assistant", profile="local", emit=sink, allowed_tools=parent_allowed)
        ):
            # Define lead (allow_spawn=True), developer (mutating=True), reviewer (readonly)
            await tools.execute_tool(
                "define_subagent",
                {
                    "name": "lead",
                    "description": "Coordinator",
                    "system_prompt": "Coordinate dev and review",
                    "tools": "spawn_subagent,local_read",
                    "llm_profile": "provider:claude",
                    "allow_spawn": True,
                    "mutating": False,
                    "persist": True,
                },
            )
            await tools.execute_tool(
                "define_subagent",
                {
                    "name": "developer",
                    "description": "Dev",
                    "system_prompt": "Write code",
                    "tools": "local_read,local_edit,shell_exec",
                    "llm_profile": "provider:deepseek",
                    "mutating": True,
                },
            )
            await tools.execute_tool(
                "define_subagent",
                {
                    "name": "reviewer",
                    "description": "Reviewer",
                    "system_prompt": "Review code",
                    "tools": "local_read,local_edit,shell_exec",  # mutating=False must strip edit/shell
                    "llm_profile": "provider:gemini",
                    "mutating": False,
                },
            )

            roster = await subagents.list_session_subagents("team-1")
            self.assertEqual({r.name for r in roster}, {"lead", "developer", "reviewer"})

            seen_profiles: list[tuple[str, set[str]]] = []

            async def fake_loop(messages, *, profile=None, allowed=None, **kwargs):
                seen_profiles.append((profile, set(allowed or set())))
                if profile == "provider:claude":
                    # Lead delegates to developer and reviewer
                    dev_out = await subagents.run_subagent(task="implement feature", agent_type="developer")
                    rev_out = await subagents.run_subagent(task="review feature", agent_type="reviewer")
                    return f"Lead done: {dev_out['summary']} | {rev_out['summary']}"
                return f"Done on {profile}"

            with patch.object(loop_mod, "_run_tool_loop", side_effect=fake_loop):
                res = await subagents.run_subagent(task="ship feature X", agent_type="lead")

        self.assertIn("provider:deepseek", res["summary"])
        self.assertIn("provider:gemini", res["summary"])
        # Verify mutating=False stripped local_edit and shell_exec from reviewer
        reviewer_entry = [allowed for prof, allowed in seen_profiles if prof == "provider:gemini"][0]
        self.assertIn("local_read", reviewer_entry)
        self.assertNotIn("local_edit", reviewer_entry)
        self.assertNotIn("shell_exec", reviewer_entry)
        # Verify depth-2 workers cannot spawn further subagents
        self.assertNotIn("spawn_subagent", reviewer_entry)
        # Verify crew_step events were emitted
        self.assertTrue(any(e.get("type") == "crew_step" and e.get("agent_id") == "lead" for e in emitted))

    async def test_subagent_max_depth_blocks_deep_recursion(self):
        config._runtime_overrides["subagent_max_depth"] = 2
        with bind_turn_context(TurnContext(session_id="s-depth", subagent_depth=2)):
            res = await subagents.run_subagent(task="nested", agent_type="general")
        self.assertIn("Maximum subagent depth", res["error"])

    def test_skill_builder_rest_api(self):
        client = TestClient(_test_app)
        r = client.get("/api/skills")
        self.assertEqual(r.status_code, 200)
        names = {s["name"] for s in r.json()["skills"]}
        self.assertIn("builtin-demo", names)

        # Validate endpoint
        draft = skills_loader.render_skill_markdown(
            name="api-skill",
            description="Created via API",
            body="Do API things.",
            mode="subagent",
            tools=["web_search"],
        )
        v = client.post("/api/skills/validate", json={"content": draft})
        self.assertEqual(v.status_code, 200)
        self.assertTrue(v.json()["valid"])

        # PUT creates skill
        p = client.put("/api/skills/api-skill", json={"content": draft})
        self.assertEqual(p.status_code, 200)
        self.assertEqual(p.json()["name"], "api-skill")

        # Cannot delete read-only builtin skill
        d_ro = client.delete("/api/skills/builtin-demo")
        self.assertEqual(d_ro.status_code, 403)

        # Can delete writable skill
        d_rw = client.delete("/api/skills/api-skill")
        self.assertEqual(d_rw.status_code, 200)
        self.assertTrue(d_rw.json()["deleted"])


if __name__ == "__main__":
    unittest.main()
