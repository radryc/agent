import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sim_memory  # noqa: E402


class SimMemoryEdgeTest(unittest.TestCase):
    def test_resolve_find_and_cycle(self):
        record = sim_memory.SIMRecord(
            aliases={"P1": "P2", "P2": "P1"},
            problems=[
                sim_memory.SIMProblemEntry(id="P3", name="third", opened_round=1)
            ],
        )
        self.assertEqual(sim_memory.resolve_problem_id(record, "P1"), "P1")
        self.assertEqual(sim_memory.resolve_problem_id(record, "P2"), "P2")
        self.assertIsNone(sim_memory.find_problem_entry(record, "P1"))
        self.assertEqual(
            sim_memory.find_problem_entry(record, "P3").name, "third"
        )

    def test_update_sim_cited_and_noop_conditions(self):
        record = sim_memory.SIMRecord()
        attempt = sim_memory.SIMAttempt(round=1, what="w")
        record = sim_memory.update_sim(
            record, root_cause="cause", attempt=attempt
        )
        self.assertEqual(record.problems[0].id, "P1")

        cited = sim_memory.SIMAttempt(round=2, what="w2")
        updated = sim_memory.update_sim(
            record, cited_problem_id="P1", root_cause="other", attempt=cited
        )
        self.assertEqual(len(updated.problems), 1)
        self.assertEqual(len(updated.problems[0].attempts), 2)

        self.assertEqual(
            len(
                sim_memory.update_sim(
                    record, root_cause="x", attempt=None
                ).problems
            ),
            1,
        )
        for cond in ("cold_start", "harness_transfer"):
            empty = sim_memory.update_sim(
                record, root_cause="x", attempt=attempt, condition=cond
            )
            self.assertEqual(empty.problems, [])

    def test_sum_utc_and_summary(self):
        self.assertRegex(sim_memory._utc_now_iso(), r"^\d{4}-\d{2}-\d{2}T")
        attempt = sim_memory.SIMAttempt(round=1, what="w", accepted=True)
        rec = sim_memory.update_sim(
            sim_memory.SIMRecord(), root_cause="c", attempt=attempt
        )
        summary = sim_memory.sim_summary(rec)
        self.assertEqual(summary["problem_count"], 1)
        self.assertEqual(summary["attempt_count"], 1)
        self.assertEqual(summary["accepted_count"], 1)

    def test_load_invalid_and_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "sim.json"
            path.write_text("{bad", encoding="utf-8")
            self.assertEqual(sim_memory.load_sim_record(path).problems, [])

            # Missing explicit path falls back to the temp-dir copy when present.
            fallback_dir = Path(tmp) / "fallback"
            fallback_dir.mkdir()
            (fallback_dir / "sim.json").write_text(
                '{"problems": [{"id": "P9", "name": "x", "opened_round": 1}]}',
                encoding="utf-8",
            )
            missing = Path(tmp) / "missing" / "sim.json"
            with patch.object(
                sim_memory, "_fallback_storage_dir", return_value=fallback_dir
            ):
                loaded = sim_memory.load_sim_record(missing)
            self.assertEqual(loaded.problems[0].id, "P9")

    def test_save_fallback_and_explicit_reraises(self):
        rec = sim_memory.SIMRecord()
        with patch.object(Path, "mkdir", side_effect=OSError("denied")), patch.object(
            sim_memory,
            "_fallback_storage_dir",
            return_value=Path(tempfile.mkdtemp()),
        ):
            out = sim_memory.save_sim_record(rec)
            self.assertTrue(out.is_file())

        with patch.object(Path, "mkdir", side_effect=OSError("denied")):
            with self.assertRaises(OSError):
                sim_memory.save_sim_record(rec, path=Path("/tmp/x/sim.json"))

    def test_configured_sim_path(self):
        import app.config as config

        saved = dict(config._runtime_overrides)
        try:
            config._runtime_overrides["steve_sim_path"] = ""
            self.assertEqual(
                sim_memory.configured_sim_path(), Path(sim_memory.DEFAULT_SIM_PATH)
            )
        finally:
            config._runtime_overrides.clear()
            config._runtime_overrides.update(saved)


class RuntimeTelemetryTest(unittest.TestCase):
    def setUp(self):
        sim_memory.reset_runtime_telemetry()

    def tearDown(self):
        sim_memory.reset_runtime_telemetry()

    def test_counters(self):
        sim_memory.record_turn_telemetry("m")
        sim_memory.record_turn_telemetry("")
        sim_memory.record_quote_repair_telemetry("m", 2)
        sim_memory.record_gate_rejection_telemetry("m", "gate_b")
        sim_memory.record_verify_telemetry("m", failed=False)
        sim_memory.record_verify_telemetry("m", failed=True)
        snap = sim_memory.get_runtime_telemetry_snapshot()
        self.assertEqual(snap["turns_total"], 2)
        self.assertEqual(snap["quote_repairs_succeeded"], 2)
        self.assertEqual(snap["gate_rejections_by_kind"], {"gate_b": 1})
        self.assertEqual(snap["verify_runs"], 2)
        self.assertEqual(snap["verify_failures_caught"], 1)
        self.assertEqual(snap["by_model"]["m"]["turns"], 1)
        self.assertEqual(snap["by_model"]["unknown"]["turns"], 1)
        self.assertEqual(snap["by_model"]["m"]["verify_failures"], 1)

        sim_memory.reset_runtime_telemetry()
        self.assertEqual(sim_memory.get_runtime_telemetry_snapshot()["turns_total"], 0)


if __name__ == "__main__":
    unittest.main()
