import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.agent import steve_draft  # noqa: E402
from app.agent import steve_harness  # noqa: E402
from app.agent import steve_verify  # noqa: E402
from app.agent.reports import ToolExecution  # noqa: E402


class SpecAndPersistenceTest(unittest.TestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    def test_resolve_model_name(self):
        self.assertEqual(steve_harness.resolve_model_name("local"), "gemma-4-E4B-it")
        self.assertEqual(steve_harness.resolve_model_name(""), "gemma-4-E4B-it")
        with patch.object(
            steve_harness, "profile_config", side_effect=ValueError("bad")
        ):
            self.assertEqual(steve_harness.resolve_model_name(""), "local")

    def test_detect_model_family(self):
        self.assertEqual(steve_harness._detect_model_family("DeepSeek-Chat"), "deepseek")
        self.assertEqual(steve_harness._detect_model_family("claude-opus"), "claude")
        self.assertEqual(steve_harness._detect_model_family("my-opus"), "claude")
        self.assertEqual(steve_harness._detect_model_family("something"), "")

    def test_effective_spec_applies_overrides_and_runtime(self):
        spec = steve_harness.HarnessSpec(
            max_rounds=10,
            model_overrides={
                "deepseek": steve_harness.ModelFamilyOverride(
                    max_rounds=7,
                    budget_reminder_ratio=0.5,
                    max_gate_rejections=2,
                    extra_prompt_clauses=["clause"],
                )
            },
        )
        eff = steve_harness.effective_spec_for_model(
            spec, "deepseek-chat", apply_runtime_settings=False
        )
        self.assertEqual(eff.max_rounds, 7)
        self.assertEqual(eff.budget_reminder_ratio, 0.5)
        self.assertEqual(eff.max_gate_rejections, 2)
        self.assertIn("clause", eff.prompt_clauses)

        config._runtime_overrides["steve_max_rounds"] = 12
        config._runtime_overrides["steve_interlock_enabled"] = False
        eff2 = steve_harness.effective_spec_for_model(spec, "deepseek-chat")
        self.assertEqual(eff2.max_rounds, 12)
        self.assertFalse(eff2.interlock_enabled)

        config._runtime_overrides["steve_max_rounds"] = "bad"
        eff3 = steve_harness.effective_spec_for_model(spec, "deepseek-chat")
        self.assertEqual(eff3.max_rounds, 7)

    def test_load_save_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "h.json"
            self.assertEqual(
                steve_harness.load_harness_spec(path).version, "seed-v1"
            )
            spec = steve_harness.HarnessSpec(version="test-v1")
            saved = steve_harness.save_harness_spec(spec, path=path)
            self.assertEqual(saved, path)
            self.assertEqual(steve_harness.load_harness_spec(path).version, "test-v1")

            path.write_text("{invalid", encoding="utf-8")
            self.assertEqual(
                steve_harness.load_harness_spec(path).version, "seed-v1"
            )

            reset = steve_harness.reset_harness_spec_to_seed(path=path)
            self.assertEqual(reset.version, "seed-v1")
            self.assertEqual(steve_harness.load_harness_spec(path).version, "seed-v1")

    def test_save_falls_back_when_default_path_unwritable(self):
        spec = steve_harness.HarnessSpec(version="fallback-test")
        with patch.object(Path, "mkdir", side_effect=OSError("denied")), patch.object(
            steve_harness, "_fallback_dir", return_value=Path(tempfile.mkdtemp())
        ):
            out = steve_harness.save_harness_spec(spec)
            self.assertTrue(out.is_file())

    def test_save_reraises_for_explicit_path(self):
        with patch.object(Path, "mkdir", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                steve_harness.save_harness_spec(
                    steve_harness.HarnessSpec(), path=Path("/tmp/x/h.json")
                )

    def test_configured_path(self):
        config._runtime_overrides["steve_harness_path"] = ""
        self.assertEqual(
            steve_harness.configured_harness_path(), Path(steve_harness.DEFAULT_HARNESS_PATH)
        )

    def test_truncate_head_tail(self):
        self.assertEqual(steve_harness.truncate_head_tail("short"), "short")
        blob = "a" * 1000 + "b" * 1000
        out = steve_harness.truncate_head_tail(blob, head_chars=100, tail_chars=100)
        self.assertIn("omitted by head+tail truncation", out)
        self.assertTrue(out.startswith("a" * 100))
        self.assertTrue(out.endswith("b" * 100))


class RepairParserTest(unittest.TestCase):
    def test_unescape_partial_raw_string(self):
        raw = 'a\\nb\\tc\\rd\\"e\\\\f\\/g\\x'
        self.assertEqual(
            steve_harness._unescape_partial_raw_string(raw),
            'a\nb\tc\rd"e\\f/g\\x',
        )

    def test_repair_single_tool_block_shapes(self):
        self.assertIsNone(steve_harness._repair_single_tool_block("no tool"))
        self.assertEqual(
            steve_harness._repair_single_tool_block('{"tool": "x"}'),
            {"tool": "x", "args": {}},
        )
        self.assertIsNone(
            steve_harness._repair_single_tool_block(
                '{"tool": "x", "args": {"path": "a"}'
            )
        )
        self.assertIsNone(
            steve_harness._repair_single_tool_block(
                '{"tool": "x", "args": {"unknown": "a"}}'
            )
        )
        block = (
            '{"tool": "workspace_edit", "args": {"path": "a.py\u0022, '
            '"replace_all": true, "line_numbers": false, "max_results": null, '
            '"start_line": 3, "end_line": 4.5, "content": "raw"}}'
        )
        parsed = steve_harness._repair_single_tool_block(block)
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed["tool"], "workspace_edit")
        args = parsed["args"]
        self.assertEqual(args["replace_all"], True)
        self.assertEqual(args["line_numbers"], False)
        self.assertIsNone(args["max_results"])
        self.assertEqual(args["start_line"], 3)
        self.assertEqual(args["end_line"], 4.5)
        self.assertEqual(args["content"], "raw")

    def test_repair_single_tool_block_filters_midline_anchor(self):
        block = (
            '{"tool": "workspace_edit", "args": {"path": "a.py", '
            '"content": "text \\"path\\": \u0022fake\u0022"}}'
        )
        parsed = steve_harness._repair_single_tool_block(block)
        self.assertIsNotNone(parsed)
        self.assertIn("fake", parsed["args"]["content"])

    def test_repair_and_extract_variants(self):
        # Standard parse wins when it covers every candidate block.
        standard = [{"tool": "x", "args": {"path": "a"}}]
        with patch.object(steve_harness.loop_mod, "_extract_tool_calls", return_value=standard):
            calls, repairs = steve_harness.repair_and_extract_tool_calls(
                '{"tool": "x", "args": {"path": "a"}}'
            )
        self.assertEqual((calls, repairs), (standard, 0))

        malformed = (
            'lead\n{"tool": "workspace_edit", "args": {"path": "a.py", '
            '"old_str": "x = "1"", "new_str": "x = "2""}}'
        )
        calls, repairs = steve_harness.repair_and_extract_tool_calls(
            malformed, enable_repair=True
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(repairs, 1)
        self.assertIn("1", calls[0]["args"]["old_str"])

        calls, repairs = steve_harness.repair_and_extract_tool_calls(
            malformed, enable_repair=False
        )
        self.assertEqual(repairs, 0)

        with patch.object(steve_harness.loop_mod, "_extract_tool_calls", return_value=[]):
            self.assertEqual(
                steve_harness.repair_and_extract_tool_calls("no tool", enable_repair=True),
                ([], 0),
            )


class InterlockExtraTest(unittest.IsolatedAsyncioTestCase):
    async def test_disabled_and_unknown_paths(self):
        draft = steve_draft.DraftOverlay("i")
        spec = steve_harness.HarnessSpec(interlock_enabled=False)
        interlock = steve_harness.ExecutionGatingInterlock(spec)
        self.assertIsNone(await interlock.check_pre_edit("../x", steve_harness.HarnessState(), draft))
        self.assertEqual(interlock.check_completion_attempt("done", steve_harness.HarnessState()), (False, ""))

        spec2 = steve_harness.HarnessSpec(require_read_before_edit=False)
        interlock2 = steve_harness.ExecutionGatingInterlock(spec2)
        self.assertIsNone(await interlock2.check_pre_edit("a.py", steve_harness.HarnessState(), draft))

        with tempfile.TemporaryDirectory() as tmp:
            draft3 = steve_draft.DraftOverlay("i2", base_root=Path(tmp))
            # New file is allowed without reading.
            self.assertIsNone(
                await interlock2.check_pre_edit("new.py", steve_harness.HarnessState(), draft3)
            )
            # Existing file already present in the draft overlay is allowed.
            await draft3.write_file("seen.py", "x")
            self.assertIsNone(
                await interlock2.check_pre_edit("seen.py", steve_harness.HarnessState(), draft3)
            )

    def test_phase_names_and_verification_commands(self):
        self.assertEqual(steve_harness._phase_task_name("workspace_grep"), "steve.locate")
        self.assertEqual(steve_harness._phase_task_name("workspace_read"), "steve.read")
        self.assertEqual(steve_harness._phase_task_name("doctor_graph_validate"), "steve.verify")
        self.assertEqual(steve_harness._phase_task_name("doctor_logs_search"), "steve.read")
        self.assertEqual(steve_harness._phase_task_name("workspace_edit"), "steve.edit")
        self.assertEqual(steve_harness._phase_task_name("workspace_verify"), "steve.verify")
        self.assertEqual(steve_harness._phase_task_name("workspace_diff"), "steve.diff")
        self.assertEqual(steve_harness._phase_task_name("other"), "steve.execute")

        self.assertEqual(
            steve_harness._verification_command_for_files(["a.go"]), "go test ./..."
        )
        self.assertEqual(
            steve_harness._verification_command_for_files(["a.py"]),
            "python3 -m unittest discover -s tests",
        )
        self.assertEqual(
            steve_harness._verification_command_for_files(["a.tsx"]), "npm run build"
        )
        self.assertEqual(
            steve_harness._verification_command_for_files(["partitions/p/x.yaml"]),
            "guardianctl partition validate-local --root ./stratatools/partitions",
        )
        self.assertTrue(
            steve_harness._verification_command_for_files(["dashboards/graph.json"]).startswith(
                "python3 .github"
            )
        )
        self.assertIn(
            "test suite",
            steve_harness._verification_command_for_files(["README.md"]),
        )

    def test_build_prompt_includes_clauses_and_context(self):
        spec = steve_harness.HarnessSpec(prompt_clauses=["Always grep callers."])
        prompt = steve_harness._build_harness_system_prompt(
            spec, None, "some context", system_prompt_override="BASE"
        )
        self.assertIn("BASE", prompt)
        self.assertIn("Always grep callers.", prompt)
        self.assertIn("some context", prompt)

        empty = steve_harness._build_harness_system_prompt(
            steve_harness.HarnessSpec(), None, "", system_prompt_override="B"
        )
        self.assertNotIn("Conversation context", empty)


class RunHarnessTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.events = []

    async def asyncTearDown(self):
        self.tmp.cleanup()

    async def _emit(self, event):
        self.events.append(event)

    def _spec(self, **kw):
        return steve_harness.HarnessSpec(**kw)

    async def _run(self, responses, *, message="hello", spec=None, draft=None, **kw):
        draft = draft or steve_draft.DraftOverlay("h", base_root=self.root)
        with (
            patch.object(
                steve_harness.loop_mod,
                "chat_completion",
                new=AsyncMock(side_effect=list(responses)),
            ),
            patch.object(steve_harness.loop_mod, "_tool_grammar", return_value=""),
            patch.object(steve_harness.sim_memory, "record_turn_telemetry"),
        ):
            return await steve_harness.run_steve_harness(
                message=message,
                session_id="h",
                spec=spec or self._spec(max_rounds=8),
                draft=draft,
                base_root=self.root,
                apply_runtime_settings=False,
                emit=self._emit,
                **kw,
            )

    async def test_conversational_turn_without_evidence_gate(self):
        text, report, traj = await self._run(["All good here."], message="hello")
        self.assertEqual(text, "All good here.")
        self.assertEqual(traj.rounds_used, 1)
        self.assertEqual(report.summary, "All good here.")
        self.assertTrue(any(e.get("status") == "started" for e in self.events))

    async def test_tool_round_edits_verify_diff_and_completes(self):
        draft = steve_draft.DraftOverlay("h", base_root=self.root)
        (self.root / "a.py").write_text("x = 1\n", encoding="utf-8")

        calls = [
            '{"tool": "workspace_read", "args": {"path": "a.py"}}',
            '{"tool": "workspace_edit", "args": {"path": "a.py", "old_str": "1", "new_str": "2"}}',
            '{"tool": "workspace_verify", "args": {}}',
            '{"tool": "workspace_diff", "args": {}}',
            "Done editing.",
            "Confirmed callers and boundary conditions.",
        ]

        async def fake_execute(name, args, allowed=None):
            if name == "workspace_read":
                return "x = 1"
            if name == "workspace_edit":
                return await draft.edit_file("a.py", "x = 1", "x = 2")
            if name == "workspace_write":
                return await draft.write_file("a.py", "x = 2")
            if name == "workspace_verify":
                return "Verification: PASS"
            if name == "workspace_diff":
                return "--- a/a.py\n+++ b/a.py"
            return "ok"

        verify_report = steve_verify.VerifyReport(
            ok=True, checked_files=["a.py"], validators_run=["python_ast"]
        )
        with (
            patch.object(steve_harness, "execute_tool", AsyncMock(side_effect=fake_execute)),
            patch.object(
                steve_harness.steve_verify,
                "run_verification",
                AsyncMock(return_value=verify_report),
            ),
        ):
            text, report, traj = await self._run(
                calls, message="fix a.py", draft=draft
            )
        self.assertIn("Confirmed", text)
        self.assertEqual(traj.files_changed, ["a.py"])
        self.assertIn("a.py", report.files_changed)
        self.assertTrue(traj.gate_triggers)

    async def test_gate_rejection_then_completion(self):
        responses = [
            "I am done without looking.",
            '{"tool": "workspace_list", "args": {}}',
            "Now done.",
        ]

        async def fake_execute(name, args, allowed=None):
            return "file list"

        with patch.object(steve_harness, "execute_tool", AsyncMock(side_effect=fake_execute)):
            text, _report, traj = await self._run(
                responses, message="fix the parser", spec=self._spec(max_rounds=6)
            )
        self.assertEqual(text, "Now done.")
        self.assertIn("gate_b_zero_evidence", traj.gate_triggers)

    async def test_parse_error_gate_and_grammar_retry(self):
        responses = [
            "not a tool call",
            "still not a tool call",
            "Finished.",
        ]
        with patch.object(steve_harness.loop_mod, "_tool_grammar", return_value="G"), patch.object(
            steve_harness.loop_mod,
            "_constrained_chat",
            new=AsyncMock(side_effect=["still broken", "still broken"]),
        ), patch.object(
            steve_harness.loop_mod,
            "looks_like_tool_attempt",
            side_effect=lambda text: text.startswith("not"),
        ):
            text, _report, traj = await self._run(
                responses, message="fix a file", spec=self._spec(max_rounds=3)
            )
        self.assertIn("gate_a_parse_error", traj.gate_triggers)

    async def test_escalation_budget_notice_and_max_rounds(self):
        draft = steve_draft.DraftOverlay("h", base_root=self.root)
        draft.edit_revision = 3  # pending unverified edit triggers budget notice
        responses = [
            '{"tool": "workspace_list", "args": {}}',
            '{"tool": "workspace_list", "args": {}}',
            "synthesis",
        ]

        async def fake_execute(name, args, allowed=None):
            return "list"

        spec = self._spec(max_rounds=3, budget_reminder_ratio=0.4)
        with (
            patch.object(steve_harness, "execute_tool", AsyncMock(side_effect=fake_execute)),
            patch.object(
                steve_harness.loop_mod,
                "_should_escalate",
                side_effect=lambda profile, round_num: round_num == 0,
            ),
            patch.object(steve_harness.sim_memory, "record_gate_rejection_telemetry"),
        ):
            _text, _report, traj = await self._run(
                responses, message="fix it", spec=spec, draft=draft
            )
        self.assertEqual(traj.rounds_used, 3)

    async def test_graph_validate_marks_verified_and_diff_errors(self):
        draft = steve_draft.DraftOverlay("h", base_root=self.root)
        responses = [
            '{"tool": "doctor_graph_validate", "args": {"path": "g.json"}}',
            '{"tool": "workspace_diff", "args": {}}',
            "done",
        ]

        async def fake_execute(name, args, allowed=None):
            if name == "doctor_graph_validate":
                return "OK (dashboard)"
            return "Error: diff failed"

        with patch.object(steve_harness, "execute_tool", AsyncMock(side_effect=fake_execute)):
            _text, _report, traj = await self._run(
                responses, message="fix graph", draft=draft
            )
        self.assertEqual(traj.executions[0].name, "doctor_graph_validate")

    async def test_zero_fabrication_guard_rewrites_text(self):
        async def fake_execute(name, args, allowed=None):
            return ""

        with (
            patch.object(steve_harness, "execute_tool", AsyncMock(side_effect=fake_execute)),
            patch.object(
                steve_harness, "zero_fabrication_ok", return_value=(False, "fabricated")
            ),
        ):
            text, _report, traj = await self._run(
                ['{"tool": "workspace_list", "args": {}}', "Made it up."],
                message="fix it",
            )
        self.assertIn("No data was returned", text)
        self.assertIn("fabricated", traj.errors)

    async def test_exception_is_recorded_and_reraised(self):
        with patch.object(
            steve_harness.loop_mod,
            "chat_completion",
            new=AsyncMock(side_effect=RuntimeError("model exploded")),
        ):
            with self.assertRaises(RuntimeError):
                await steve_harness.run_steve_harness(
                    message="hi",
                    session_id="h",
                    spec=self._spec(),
                    base_root=self.root,
                    apply_runtime_settings=False,
                    emit=self._emit,
                )
        self.assertTrue(any(e.get("status") == "failed" for e in self.events))


if __name__ == "__main__":
    unittest.main()
