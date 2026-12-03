import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sim_memory  # noqa: E402
from app.agent import steve_benchmark as bench  # noqa: E402
from app.agent import steve_crsi as crsi  # noqa: E402
from app.agent import steve_harness as harness  # noqa: E402


def _outcome(task_id="evo-x", split="evolve", passed=True):
    return bench.TaskOutcome(
        task_id=task_id,
        split=split,
        domain="python_bugfix",
        passed=passed,
        score=1.0 if passed else 0.0,
        reason="ok",
    )


class SplitEvaluationTest(unittest.TestCase):
    def test_ids_feedback_and_summary(self):
        ev = crsi.SplitEvaluation(
            split="evolve",
            score=50.0,
            passed_count=1,
            total_count=2,
            outcomes=[_outcome("a", passed=True), _outcome("b", passed=False)],
        )
        self.assertEqual(ev.passed_task_ids, {"a"})
        self.assertEqual(ev.failed_task_ids, {"b"})
        feedback = ev.to_optimizer_feedback()
        self.assertEqual(feedback["evolve_score"], 50.0)
        self.assertEqual(len(feedback["tasks"]), 2)
        with self.assertRaises(ValueError):
            crsi.SplitEvaluation("held_out", 0, 0, 0).to_optimizer_feedback()

        summary = crsi.CRSIRunSummary(
            condition="full_sim",
            policy_model="m",
            initial_harness=harness.seed_harness_spec(),
            final_harness=harness.seed_harness_spec(),
            final_sim=sim_memory.SIMRecord(),
            evolve_before=10.0,
            evolve_after=20.0,
            held_out_before=5.0,
            held_out_after=7.5,
        )
        self.assertEqual(summary.held_out_delta, 2.5)


class JsonExtractionTest(unittest.TestCase):
    def test_extract_json_dict(self):
        self.assertEqual(crsi._extract_json_dict('{"a": 1}'), {"a": 1})
        self.assertEqual(
            crsi._extract_json_dict('```json\n{"a": 1}\n```'), {"a": 1}
        )
        self.assertEqual(crsi._extract_json_dict('```\n{"a": 1}\n```'), {"a": 1})
        self.assertIsNone(crsi._extract_json_dict("no json"))
        self.assertIsNone(crsi._extract_json_dict("{bad"))
        self.assertIsNone(crsi._extract_json_dict("[1]"))
        self.assertIsNone(crsi._extract_json_dict(""))


class SpecPatchTest(unittest.TestCase):
    def test_apply_spec_patch(self):
        base = harness.seed_harness_spec()
        self.assertIsNone(crsi.apply_spec_patch(base, {}, new_version="v", policy_model="m", domain="d"))
        self.assertIsNone(
            crsi.apply_spec_patch(
                base, {"version": "x"}, new_version="v", policy_model="m", domain="d"
            )
        )
        self.assertIsNone(
            crsi.apply_spec_patch(
                base, {"max_rounds": 99}, new_version="v", policy_model="m", domain="d"
            )
        )
        self.assertIsNone(
            crsi.apply_spec_patch(
                base, {"max_rounds": base.max_rounds}, new_version="v", policy_model="m", domain="d"
            )
        )
        patched = crsi.apply_spec_patch(
            base,
            {"max_rounds": 12, "parent_version": "hacked"},
            new_version="crsi-r1-s1",
            policy_model="m",
            domain="d",
        )
        self.assertIsNotNone(patched)
        self.assertEqual(patched.max_rounds, 12)
        self.assertEqual(patched.parent_version, base.version)
        self.assertEqual(patched.version, "crsi-r1-s1")
        self.assertEqual(patched.evolved_with_model, "m")
        self.assertEqual(patched.evolved_on_domain, "d")

    def test_screen_rejects_empty_root_cause(self):
        base = harness.seed_harness_spec()
        manifest = crsi.CandidateManifest(
            sample_id="",
            root_cause="   ",
            rationale="r",
            what="w",
            predicted_tasks=[],
            spec_patch={"max_rounds": 12},
        )
        self.assertEqual(
            crsi.screen_candidates(
                base, [manifest], round_num=0, policy_model="m", domain="d"
            ),
            [],
        )


class EvaluateSplitTest(unittest.IsolatedAsyncioTestCase):
    async def test_wrong_split_raises(self):
        task = bench.list_tasks("evolve")[0]
        with self.assertRaises(ValueError):
            await crsi.evaluate_split(
                harness.seed_harness_spec(), "held_out", profiles=["local"], tasks=[task]
            )

    async def test_rollouts_and_empty_suite(self):
        calls = []

        async def fake_rollout(task, spec, *, profile="local"):
            calls.append(profile)
            return _outcome(task.id, split=task.split, passed=True)

        with patch.object(
            bench, "run_single_task_rollout", AsyncMock(side_effect=fake_rollout)
        ):
            ev = await crsi.evaluate_split(
                harness.seed_harness_spec(),
                "evolve",
                profiles=["a", "b"],
                rollouts_per_task=2,
                tasks=bench.list_tasks("evolve")[:1],
            )
        self.assertEqual(ev.total_count, 4)
        self.assertEqual(ev.passed_count, 4)
        self.assertEqual(calls, ["a", "a", "b", "b"])

        empty = await crsi.evaluate_split(
            harness.seed_harness_spec(), "evolve", profiles=["a"], tasks=[]
        )
        self.assertEqual(empty.total_count, 0)
        self.assertEqual(empty.score, 0.0)


class ProposeSelectTest(unittest.IsolatedAsyncioTestCase):
    async def test_propose_candidates_parsing(self):
        base = crsi.SplitEvaluation("evolve", 0.0, 0, 0, [])
        payload = {
            "candidates": [
                {
                    "sample_id": "s1",
                    "root_cause": "r",
                    "rationale": "x",
                    "what": "w",
                    "predicted_tasks": [],
                    "spec_patch": {"max_rounds": 12},
                },
                "junk",
                {"sample_id": "invalid"},
            ]
        }
        with patch.object(
            crsi, "chat_completion", AsyncMock(return_value=json.dumps(payload))
        ):
            out = await crsi.propose_candidates(
                harness.seed_harness_spec(),
                base,
                [],
                "sim",
                k=2,
                optimizer_profile="local",
                policy_model="m",
            )
        self.assertEqual(len(out), 1)
        self.assertEqual(out[0].sample_id, "s1")

        with patch.object(
            crsi, "chat_completion", AsyncMock(return_value="not json")
        ):
            out2 = await crsi.propose_candidates(
                harness.seed_harness_spec(),
                base,
                [],
                "sim",
                k=2,
                optimizer_profile="local",
                policy_model="m",
            )
        self.assertEqual(out2, [])

        with patch.object(
            crsi, "chat_completion", AsyncMock(return_value='{"candidates": "bad"}')
        ):
            out3 = await crsi.propose_candidates(
                harness.seed_harness_spec(),
                base,
                [],
                "sim",
                k=2,
                optimizer_profile="local",
                policy_model="m",
            )
        self.assertEqual(out3, [])

    def _triple(self, sample_id, score, passed_ids):
        manifest = crsi.CandidateManifest(
            sample_id=sample_id, root_cause="r", rationale="x", what="w"
        )
        ev = crsi.SplitEvaluation(
            "evolve",
            score,
            len(passed_ids),
            len(passed_ids),
            [_outcome(tid, passed=True) for tid in passed_ids],
        )
        return manifest, harness.seed_harness_spec(), ev

    async def test_select_no_eligible(self):
        base = crsi.SplitEvaluation("evolve", 90.0, 9, 10, [])
        chosen = await crsi.select_candidate(
            harness.seed_harness_spec(),
            base,
            [self._triple("s1", 50.0, ["a"])],
            "sim",
            optimizer_profile="local",
        )
        self.assertIsNone(chosen)

    async def test_select_selector_decisions(self):
        base = crsi.SplitEvaluation("evolve", 50.0, 1, 2, [_outcome("a", passed=True)])
        triples = [
            self._triple("s1", 60.0, ["a", "b"]),
            self._triple("s2", 55.0, ["a", "c"]),
        ]
        with patch.object(
            crsi,
            "chat_completion",
            AsyncMock(return_value='{"selected_sample": "s2", "rationale": "r"}'),
        ):
            chosen = await crsi.select_candidate(
                harness.seed_harness_spec(), base, triples, "sim", optimizer_profile="local"
            )
        self.assertEqual(chosen[0].sample_id, "s2")

        with patch.object(
            crsi,
            "chat_completion",
            AsyncMock(return_value='{"selected_sample": "", "rationale": "no"}'),
        ):
            self.assertIsNone(
                await crsi.select_candidate(
                    harness.seed_harness_spec(), base, triples, "sim", optimizer_profile="local"
                )
            )

        with patch.object(
            crsi, "chat_completion", AsyncMock(return_value="not json")
        ):
            fallback = await crsi.select_candidate(
                harness.seed_harness_spec(), base, triples, "sim", optimizer_profile="local"
            )
        self.assertEqual(fallback[0].sample_id, "s1")

        with patch.object(
            crsi,
            "chat_completion",
            AsyncMock(return_value='{"selected_sample": "unknown", "rationale": "x"}'),
        ):
            fb2 = await crsi.select_candidate(
                harness.seed_harness_spec(), base, triples, "sim", optimizer_profile="local"
            )
        self.assertEqual(fb2[0].sample_id, "s1")


class RunCrsiEdgeTest(unittest.IsolatedAsyncioTestCase):
    def _config(self, **kw):
        base = dict(
            rounds=1,
            candidates_per_round=1,
            rollouts_per_task=1,
            condition="full_sim",
            policy_profile="local",
            optimizer_profile="local",
        )
        base.update(kw)
        return crsi.CRSIConfig(**base)

    async def test_zero_rounds_and_cold_start(self):
        async def fake_rollout(task, spec, *, profile="local"):
            return _outcome(task.id, split=task.split, passed=False)

        with patch.object(
            bench, "run_single_task_rollout", AsyncMock(side_effect=fake_rollout)
        ):
            summary = await crsi.run_crsi(self._config(rounds=0, condition="cold_start"))
        self.assertEqual(summary.evolve_before, 0.0)
        self.assertEqual(summary.rounds, [])
        self.assertEqual(summary.final_sim.problems, [])

    async def test_transfer_conditions_prune_sim(self):
        sim = sim_memory.update_sim(
            sim_memory.SIMRecord(),
            root_cause="cause",
            attempt=sim_memory.SIMAttempt(round=1, what="w"),
        )

        async def fake_rollout(task, spec, *, profile="local"):
            return _outcome(task.id, split=task.split, passed=False)

        for condition in ("harness_transfer", "problem_only"):
            with patch.object(
                harness, "load_harness_spec", return_value=harness.seed_harness_spec()
            ), patch.object(
                bench, "run_single_task_rollout", AsyncMock(side_effect=fake_rollout)
            ):
                summary = await crsi.run_crsi(
                    self._config(rounds=0, condition=condition), starting_sim=sim
                )
            if condition == "harness_transfer":
                self.assertEqual(summary.final_sim.problems, [])
            else:
                self.assertEqual(len(summary.final_sim.problems), 1)
                self.assertEqual(summary.final_sim.problems[0].attempts, [])
                self.assertEqual(sim.problems[0].attempts[0].what, "w")

    async def test_multi_model_profile_join(self):
        async def fake_rollout(task, spec, *, profile="local"):
            return _outcome(task.id, split=task.split, passed=False)

        with patch.object(
            bench, "run_single_task_rollout", AsyncMock(side_effect=fake_rollout)
        ):
            summary = await crsi.run_crsi(
                self._config(rounds=0, multi_model_profiles=["local", "local"])
            )
        self.assertIn("+", summary.policy_model)


if __name__ == "__main__":
    unittest.main()
