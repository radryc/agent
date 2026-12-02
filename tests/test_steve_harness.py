import importlib.util
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sim_memory  # noqa: E402
from app.agent import sre_flow  # noqa: E402
from app.agent import steve_draft  # noqa: E402
from app.agent import steve_harness  # noqa: E402
from app.agent import workspace  # noqa: E402
from app.agent.contracts import IncidentVerdict, TelemetryReport, TopologyReport  # noqa: E402
from app.auth.api_auth import require_admin_auth, require_api_auth  # noqa: E402

if importlib.util.find_spec("prometheus_client") is None:
    from starlette.middleware.base import BaseHTTPMiddleware

    class _NoopMetricsMiddleware(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            return await call_next(request)

    with patch.dict(
        sys.modules,
        {
            "app.telemetry.otel": MagicMock(),
            "app.telemetry.metrics": MagicMock(MetricsMiddleware=_NoopMetricsMiddleware),
        },
    ):
        from app.main import app as main_app  # noqa: E402
else:
    from app.main import app as main_app  # noqa: E402


class QuoteRepairAndTruncationTest(unittest.TestCase):
    def test_quote_repair_recovers_unescaped_quotes_and_newlines(self):
        malformed = (
            'I will patch the Go handler now.\n'
            '{"tool": "workspace_edit", "args": {"path": "cmd/srv/main.go", '
            '"old_str": "fmt.Println("broken")", '
            '"new_str": "fmt.Println("healthy")\nlog.Println("ok")"}}'
        )
        calls, repairs = steve_harness.repair_and_extract_tool_calls(
            malformed, enable_repair=True
        )
        self.assertEqual(len(calls), 1)
        self.assertEqual(repairs, 1)
        self.assertEqual(calls[0]["tool"], "workspace_edit")
        self.assertEqual(calls[0]["args"]["path"], "cmd/srv/main.go")
        self.assertEqual(calls[0]["args"]["old_str"], 'fmt.Println("broken")')
        self.assertIn('fmt.Println("healthy")', calls[0]["args"]["new_str"])
        self.assertIn('log.Println("ok")', calls[0]["args"]["new_str"])

    def test_quote_repair_disabled_falls_back_cleanly(self):
        malformed = (
            '{"tool": "workspace_edit", "args": {"path": "a.py", "old_str": "x = "1"", "new_str": "x = "2""}}'
        )
        calls, repairs = steve_harness.repair_and_extract_tool_calls(
            malformed, enable_repair=False
        )
        self.assertEqual(calls, [])
        self.assertEqual(repairs, 0)

    def test_head_tail_truncation_preserves_header_and_traceback(self):
        header = "HEADER_ANCHOR: module header\n"
        middle = "line_filler\n" * 600
        footer = "Traceback (most recent call last):\nAssertionError: TAIL_ANCHOR"
        blob = header + middle + footer
        out = steve_harness.truncate_head_tail(blob, head_chars=200, tail_chars=200)
        self.assertIn("HEADER_ANCHOR", out)
        self.assertIn("TAIL_ANCHOR", out)
        self.assertIn("omitted by head+tail truncation", out)


class ExecutionGatingInterlockTest(unittest.IsolatedAsyncioTestCase):
    async def test_interlock_gates_and_bounded_exit(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "svc.py").write_text("def run():\n    return 1\n", encoding="utf-8")
            draft = steve_draft.DraftOverlay(session_id="s-gate", base_root=root)
            spec = steve_harness.HarnessSpec(max_gate_rejections=3)
            interlock = steve_harness.ExecutionGatingInterlock(
                spec, task_requires_evidence=True
            )
            state = steve_harness.HarnessState()

            # Pre-edit unread guard blocks blind edit on existing file
            pre_err = await interlock.check_pre_edit("svc.py", state, draft)
            self.assertIsNotNone(pre_err)
            self.assertIn("Refusing blind edit", pre_err)

            # Gate A: unrecovered parse error
            state.last_turn_had_parse_error = True
            rejected, msg = interlock.check_completion_attempt("Done!", state)
            self.assertTrue(rejected)
            self.assertIn("failed JSON parsing", msg)

            # Gate B: zero evidence
            state.consecutive_rejections = 0
            rejected, msg = interlock.check_completion_attempt("All fixed!", state)
            self.assertTrue(rejected)
            self.assertIn("without inspecting the workspace", msg)

            # Gate C1: unverified edit
            state.consecutive_rejections = 0
            state.evidence_calls = 1
            state.edit_revision = 1
            state.verified_revision = 0
            rejected, msg = interlock.check_completion_attempt("Edited!", state)
            self.assertTrue(rejected)
            self.assertIn("workspace_verify", msg)

            # Gate D: active verify errors
            state.consecutive_rejections = 0
            state.verified_revision = 1
            state.last_verify_errors = ["svc.py:2: SyntaxError"]
            rejected, msg = interlock.check_completion_attempt("Verified!", state)
            self.assertTrue(rejected)
            self.assertIn("SyntaxError", msg)

            # Gate C2: undiffed edit
            state.consecutive_rejections = 0
            state.last_verify_errors = []
            state.diffed_revision = 0
            rejected, msg = interlock.check_completion_attempt("Ready!", state)
            self.assertTrue(rejected)
            self.assertIn("workspace_diff", msg)

            # Advisory P3/P8 Contract & Quality notice fires once, then allows completion
            state.consecutive_rejections = 0
            state.diffed_revision = 1
            rejected, msg = interlock.check_completion_attempt("Summary!", state)
            self.assertTrue(rejected)
            self.assertIn("Deliverable Contract & Quality Audit", msg)

            rejected2, _ = interlock.check_completion_attempt("Final summary!", state)
            self.assertFalse(rejected2)

            # Bounded exit: never deadlocks past max_gate_rejections
            stuck_state = steve_harness.HarnessState(consecutive_rejections=3)
            rejected_stuck, _ = interlock.check_completion_attempt("Exit", stuck_state)
            self.assertFalse(rejected_stuck)


class EndToEndSteveHarnessAndFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        (self.root / "app.py").write_text(
            "def compute_quota(used: int, limit: int) -> bool:\n"
            "    return used > limit\n",
            encoding="utf-8",
        )
        self.mount_patch = patch.object(
            workspace, "mount_root", return_value=self.root
        )
        self.fuse_patch = patch.object(
            workspace, "fuse_mount_active", return_value=True
        )
        self.mount_patch.start()
        self.fuse_patch.start()
        sre_flow._pending_approvals.clear()

    async def asyncTearDown(self):
        self.fuse_patch.stop()
        self.mount_patch.stop()
        steve_draft.discard_session_draft("sess-e2e")
        steve_draft.discard_session_draft("sess-collab")
        sre_flow._pending_approvals.clear()
        self.tmp.cleanup()

    async def test_code_fix_turn_stages_draft_emits_approval_and_applies_or_discards(self):
        responses = [
            '{"tool": "workspace_read", "args": {"path": "app.py", "line_numbers": true}}',
            # Intentionally include unescaped inner quotes to exercise quote-repair in-loop!
            '{"tool": "workspace_edit", "args": {"path": "app.py", '
            '"old_str": "    return used > limit", '
            '"new_str": "    # enforce strict "at-or-above" quota\n    return used >= limit"}}',
            # Premature completion before verify -> interlock should catch Gate C1!
            "I updated the quota check.",
            '{"tool": "workspace_verify", "args": {}}',
            '{"tool": "workspace_diff", "args": {}}',
            "Updated `compute_quota` to trigger at `used >= limit`.",
            "Confirmed callers and boundary conditions; `compute_quota` now checks `used >= limit`.",
        ]
        events: list[dict] = []
        saved_messages: list[tuple] = []

        async def collect(ev: dict) -> None:
            events.append(ev)

        async def fake_add_message(sid, role, content, persona=None, metadata=None):
            saved_messages.append((sid, role, content, persona, metadata))

        with (
            patch("app.agent.loop.chat_completion", new=AsyncMock(side_effect=responses)),
            patch("app.agent.loop._tool_grammar", return_value=""),
            patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock(side_effect=fake_add_message)),
            patch("app.agent.sre_flow._history_context", new=AsyncMock(return_value="")),
            patch("app.agent.sre_flow._view_context", new=AsyncMock(side_effect=lambda m: (m, ""))),
            patch("app.agent.sre_flow.runtime_bool", side_effect=lambda k, default=False: False if k == "auto_push_enabled" else True),
        ):
            text = await sre_flow.run_turn(
                "Fix the off-by-one bug in compute_quota in app.py",
                "sess-e2e",
                persona_id="steve",
                emit=collect,
            )

        self.assertIn("Approval required before `workspace_apply_draft`", text)
        assistant_meta = [m[4] for m in saved_messages if m[1] == "assistant"][-1]
        self.assertIsNotNone(assistant_meta)
        steve_meta = assistant_meta["steve"]
        self.assertEqual(steve_meta["files_changed"], ["app.py"])
        self.assertGreaterEqual(steve_meta["quote_repairs"], 1)
        self.assertIn("gate_c1_unverified_edit", steve_meta["gate_triggers"])

        # Disk file is still untouched until operator approves!
        self.assertIn(
            "return used > limit",
            (self.root / "app.py").read_text(encoding="utf-8"),
        )

        approvals = [e for e in events if e.get("type") == "approval_required"]
        self.assertEqual(len(approvals), 1)
        approval = approvals[0]
        self.assertEqual(approval["tool"], "workspace_apply_draft")
        self.assertIn("+    return used >= limit", approval.get("diff", ""))

        # Approve and verify staged changes write through to workspace
        with patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock()):
            res = await sre_flow.resolve_approval(
                approval["id"], True, session_id="sess-e2e"
            )
        self.assertTrue(res["approved"])
        self.assertIn(
            "return used >= limit",
            (self.root / "app.py").read_text(encoding="utf-8"),
        )

    async def test_rejecting_approval_discards_session_draft(self):
        draft = steve_draft.get_or_create_session_draft("sess-e2e", base_root=self.root)
        await draft.edit_file("app.py", "used > limit", "used >= limit")

        req = sre_flow._register_approval(
            "sess-e2e",
            "workspace_apply_draft",
            {"commit_message": "", "push": False},
            rationale="Apply 1 file",
            diff=draft.compute_unified_diff(),
        )
        with patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock()):
            out = await sre_flow.resolve_approval(req.id, False, session_id="sess-e2e")
        self.assertFalse(out["approved"])
        self.assertIn("discarded", out["text"])
        self.assertFalse(steve_draft.has_staged_changes("sess-e2e"))

    async def test_crew_collab_combines_otto_verdict_and_steve_proposal(self):
        fake_verdict = IncidentVerdict(
            summary="Quota check off-by-one in monofs",
            root_cause_partition="monofs",
            root_cause_service="quota",
            confidence=0.88,
            recommended_action="patch_code",
            otto_response="Quota service allows one extra request at the boundary.",
        )
        steve_llm = [
            '{"tool": "workspace_read", "args": {"path": "app.py", "line_numbers": true}}',
            '{"tool": "workspace_edit", "args": {"path": "app.py", "old_str": "return used > limit", "new_str": "return used >= limit"}}',
            '{"tool": "workspace_verify", "args": {}}',
            '{"tool": "workspace_diff", "args": {}}',
            "Patched boundary check.",
            "Confirmed patch.",
        ]
        events: list[dict] = []
        saved_messages: list[tuple] = []

        async def collect(ev: dict) -> None:
            events.append(ev)

        async def fake_add_message(sid, role, content, persona=None, metadata=None):
            saved_messages.append((sid, role, content, persona, metadata))

        with (
            patch(
                "app.agent.sre_flow._run_diagnostic",
                new=AsyncMock(
                    return_value=(
                        TelemetryReport(partition="monofs"),
                        TopologyReport(partition="monofs"),
                        fake_verdict,
                        [],
                    )
                ),
            ),
            patch("app.agent.loop.chat_completion", new=AsyncMock(side_effect=steve_llm)),
            patch("app.agent.loop._tool_grammar", return_value=""),
            patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock(side_effect=fake_add_message)),
            patch("app.agent.sre_flow._history_context", new=AsyncMock(return_value="")),
            patch("app.agent.sre_flow._view_context", new=AsyncMock(side_effect=lambda m: (m, ""))),
            patch("app.agent.sre_flow.runtime_bool", side_effect=lambda k, default=False: False if k == "auto_push_enabled" else True),
        ):
            text = await sre_flow.run_turn(
                "Check the failing trace for monofs and patch the handler in app.py",
                "sess-collab",
                persona_id="otto",
                emit=collect,
                force_route="crew_collab",
            )

        self.assertIn("## Software Steve", text)
        assistant_meta = [m[4] for m in saved_messages if m[1] == "assistant"][-1]
        self.assertIn("verdict", assistant_meta)
        self.assertIn("steve", assistant_meta)


class SteveHarnessApiTest(unittest.TestCase):
    def test_get_and_reset_steve_harness_preserves_sim_history(self):
        with tempfile.TemporaryDirectory() as tmp:
            h_path = Path(tmp) / "steve_harness.json"
            s_path = Path(tmp) / "steve_sim.json"

            evolved = steve_harness.HarnessSpec(
                version="crsi-r2-s1",
                parent_version="seed-v1",
                max_rounds=14,
                prompt_clauses=["Always grep callers after signature changes."],
            )
            steve_harness.save_harness_spec(evolved, path=h_path)

            sim_rec = sim_memory.update_sim(
                sim_memory.SIMRecord(),
                root_cause="Missed caller sites after signature change",
                attempt=sim_memory.SIMAttempt(
                    round=1,
                    sample="s1",
                    what="Added caller grep clause",
                    predicted=["evo-signature-caller-sync"],
                    fixed=["evo-signature-caller-sync"],
                    policy_model="qwen3.5-9b",
                ),
            )
            sim_memory.save_sim_record(sim_rec, path=s_path)

            main_app.dependency_overrides[require_api_auth] = lambda: None
            main_app.dependency_overrides[require_admin_auth] = lambda: None
            try:
                with (
                    patch.object(steve_harness, "configured_harness_path", return_value=h_path),
                    patch.object(sim_memory, "configured_sim_path", return_value=s_path),
                ):
                    client = TestClient(main_app)
                    status_res = client.get("/api/agent/steve/harness")
                    self.assertEqual(status_res.status_code, 200)
                    body = status_res.json()
                    self.assertEqual(body["harness"]["version"], "crsi-r2-s1")
                    self.assertEqual(body["sim"]["problem_count"], 1)

                    reset_res = client.post("/api/agent/steve/harness/reset")
                    self.assertEqual(reset_res.status_code, 200)
                    reset_body = reset_res.json()
                    self.assertEqual(reset_body["harness"]["version"], "seed-v1")
                    # SIM history MUST survive harness reset (§F.6)!
                    self.assertEqual(reset_body["sim"]["problem_count"], 1)
                    self.assertEqual(reset_body["sim"]["accepted_count"], 1)
            finally:
                main_app.dependency_overrides.pop(require_api_auth, None)
                main_app.dependency_overrides.pop(require_admin_auth, None)


class SteveMainChatAndTurnStatsTest(unittest.IsolatedAsyncioTestCase):
    async def test_conversational_steve_chat_answers_in_single_round_with_turn_stats(self):
        events: list[dict] = []
        saved_messages: list[tuple] = []

        async def collect(ev: dict) -> None:
            events.append(ev)

        async def fake_add_message(sid, role, content, persona=None, metadata=None):
            saved_messages.append((sid, role, content, persona, metadata))

        mock_chat = AsyncMock(
            return_value="A B-tree keeps keys sorted across balanced high-fanout nodes for O(log n) lookups."
        )
        with (
            patch("app.agent.loop.chat_completion", new=mock_chat),
            patch("app.agent.loop._tool_grammar", return_value=""),
            patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock(side_effect=fake_add_message)),
            patch("app.agent.sre_flow._history_context", new=AsyncMock(return_value="")),
            patch("app.agent.sre_flow._view_context", new=AsyncMock(side_effect=lambda m: (m, ""))),
        ):
            text = await sre_flow.run_turn(
                "Explain how a B-tree works in one sentence.",
                "sess-main-chat",
                persona_id="steve",
                emit=collect,
            )

        # Single LLM call — Gate B did not force unnecessary workspace scanning!
        self.assertEqual(mock_chat.await_count, 1)
        self.assertIn("B-tree", text)

        stats_events = [e for e in events if e.get("type") == "turn_stats"]
        self.assertEqual(len(stats_events), 1)
        stats = stats_events[0]["stats"]
        self.assertGreater(stats["completion_tokens"], 0)
        self.assertGreaterEqual(stats["elapsed_ms"], 1)
        self.assertEqual(stats["rounds"], 1)

        assistant_meta = [m[4] for m in saved_messages if m[1] == "assistant"][-1]
        self.assertIn("stats", assistant_meta)
        self.assertEqual(assistant_meta["stats"]["rounds"], 1)

    async def test_llama_cpp_usage_and_timings_recorded_accurately(self):
        from app.llm import client as llm_client

        fake_resp = MagicMock()
        fake_resp.raise_for_status = MagicMock()
        fake_resp.json.return_value = {
            "model": "gemma-4-E4B-it",
            "choices": [{"message": {"content": "Hello from llama.cpp!"}}],
            "usage": {"prompt_tokens": 420, "completion_tokens": 84, "total_tokens": 504},
            "timings": {
                "prompt_n": 420,
                "prompt_ms": 120.0,
                "predicted_n": 84,
                "predicted_ms": 1680.0,
                "predicted_per_second": 50.0,
            },
        }
        mock_http = MagicMock()
        mock_http.post = AsyncMock(return_value=fake_resp)

        with (
            llm_client.bind_turn_stats() as collector,
            patch.object(
                llm_client,
                "_get_client",
                return_value=(
                    mock_http,
                    {
                        "id": "local",
                        "base_url": "http://llm:8080",
                        "model": "gemma-4-E4B-it",
                        "chat_path": "/v1/chat/completions",
                        "supports_grammar": True,
                        "extra": {},
                    },
                ),
            ),
        ):
            out = await llm_client.chat_completion(
                [{"role": "user", "content": "hi"}], stream=False, profile="local"
            )
            snap = collector.snapshot(elapsed_ms=1810.0)

        self.assertEqual(out, "Hello from llama.cpp!")
        self.assertFalse(snap["estimated"])
        self.assertEqual(snap["prompt_tokens"], 420)
        self.assertEqual(snap["completion_tokens"], 84)
        self.assertEqual(snap["total_tokens"], 504)
        self.assertEqual(snap["tokens_per_second"], 50.0)
        self.assertEqual(snap["prompt_per_second"], 3500.0)
        self.assertEqual(snap["model"], "gemma-4-E4B-it")


if __name__ == "__main__":
    unittest.main()
