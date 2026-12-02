import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sim_memory  # noqa: E402
from app.agent import steve_benchmark as bench_mod  # noqa: E402
from app.agent import steve_crsi as crsi_mod  # noqa: E402
from app.agent import steve_harness as harness_mod  # noqa: E402


class SIMMemoryTest(unittest.TestCase):
    def test_update_sim_merges_duplicate_root_causes_with_aliases(self):
        rec = sim_memory.SIMRecord()
        att1 = sim_memory.SIMAttempt(
            round=1,
            sample="s1",
            what="Enable budget reminder at 0.7",
            predicted=["evo-py-off-by-one"],
            fixed=["evo-py-off-by-one"],
            policy_model="gemma-4-E4B-it",
        )
        rec = sim_memory.update_sim(
            rec,
            root_cause="Exhausts round budget before running verification.",
            attempt=att1,
            condition="full_sim",
        )
        self.assertEqual(len(rec.problems), 1)
        self.assertEqual(rec.problems[0].id, "P1")

        # Same root cause (different whitespace/casing/trailing dot) merges into P1 with alias P2->P1
        att2 = sim_memory.SIMAttempt(
            round=2,
            sample="s2",
            what="Increase max_rounds to 12",
            predicted=["evo-retry-backoff-bounds"],
            fixed=["evo-retry-backoff-bounds"],
            policy_model="deepseek-chat",
        )
        rec = sim_memory.update_sim(
            rec,
            root_cause="  exhausts round budget before running verification  ",
            attempt=att2,
            condition="full_sim",
        )
        self.assertEqual(len(rec.problems), 1)
        self.assertEqual(rec.aliases.get("P2"), "P1")
        self.assertEqual(len(rec.problems[0].attempts), 2)
        self.assertEqual(sim_memory.resolve_problem_id(rec, "P2"), "P1")

    def test_carry_and_render_across_all_four_transfer_conditions(self):
        rec = sim_memory.update_sim(
            sim_memory.SIMRecord(),
            root_cause="Malformed JSON quotes in Go code edits",
            attempt=sim_memory.SIMAttempt(
                round=1,
                sample="s1",
                what="Enable quote-repair parser",
                predicted=["evo-quoted-json-escape"],
                fixed=["evo-quoted-json-escape"],
                policy_model="qwen3.5-9b",
            ),
            condition="full_sim",
        )

        # 1. cold_start & 2. harness_transfer -> empty SIM
        for cond in ("cold_start", "harness_transfer"):
            carried = sim_memory.carry_to_target(
                rec,
                source_arm="stage1",
                source_domain="strata_v1",
                source_policy_model="qwen3.5-9b",
                target_arm="stage2",
                condition=cond,
            )
            self.assertEqual(len(carried.problems), 0)
            rendered = sim_memory.render_for_optimizer(carried, condition=cond)
            self.assertIn("disabled", rendered)

        # 3. problem_only -> keeps root-cause diagnosis, strips attempts
        prob_only = sim_memory.carry_to_target(
            rec,
            source_arm="stage1",
            source_domain="strata_v1",
            source_policy_model="qwen3.5-9b",
            target_arm="stage2",
            condition="problem_only",
        )
        self.assertEqual(len(prob_only.problems), 1)
        self.assertEqual(prob_only.problems[0].attempts, [])
        rendered_po = sim_memory.render_for_optimizer(prob_only, condition="problem_only")
        self.assertIn("Malformed JSON quotes", rendered_po)
        self.assertNotIn("Enable quote-repair parser", rendered_po)

        # 4. full_sim -> preserves problems, attempts, provenance, and 8-rule guidance
        full = sim_memory.carry_to_target(
            rec,
            source_arm="stage1",
            source_domain="strata_v1",
            source_policy_model="qwen3.5-9b",
            target_arm="stage2",
            condition="full_sim",
        )
        self.assertEqual(full.carried_from["policy_model"], "qwen3.5-9b")
        rendered_full = sim_memory.render_for_optimizer(full, condition="full_sim")
        self.assertIn("Self-Improvement Memory (SIM) Usage Guidelines:", rendered_full)
        self.assertIn("Enable quote-repair parser", rendered_full)


class BenchmarkAndCRSIFirewallTest(unittest.IsolatedAsyncioTestCase):
    def test_benchmark_splits_disjoint_and_fail_unedited(self):
        evolve = bench_mod.evolve_task_ids()
        held_out = {t.id for t in bench_mod.list_tasks("held_out")}
        self.assertEqual(len(evolve), 6)
        self.assertEqual(len(held_out), 6)
        self.assertEqual(evolve & held_out, set())
        for task in bench_mod.list_tasks():
            passed, _ = task.verifier(dict(task.seed_files))
            self.assertFalse(passed, f"Task {task.id} should fail in unedited seed state")

    def test_held_out_feedback_serialization_raises(self):
        ev = crsi_mod.SplitEvaluation(
            split="held_out", score=50.0, passed_count=3, total_count=6, outcomes=[]
        )
        with self.assertRaises(ValueError):
            ev.to_optimizer_feedback()

    def test_screen_candidates_enforces_bounds_dedup_and_held_out_firewall(self):
        base = harness_mod.seed_harness_spec()
        manifests = [
            # Rejected: cites held_out task ID!
            crsi_mod.CandidateManifest(
                sample_id="s1",
                root_cause="Leak check",
                rationale="r",
                what="w",
                predicted_tasks=["eval-py-rate-window"],
                spec_patch={"max_rounds": 12},
            ),
            # Rejected: out-of-bounds max_rounds=99
            crsi_mod.CandidateManifest(
                sample_id="s2",
                root_cause="Too many rounds",
                rationale="r",
                what="w",
                predicted_tasks=["evo-py-off-by-one"],
                spec_patch={"max_rounds": 99},
            ),
            # Accepted
            crsi_mod.CandidateManifest(
                sample_id="s3",
                root_cause="Needs caller grep reminder",
                rationale="r",
                what="Add caller check clause",
                predicted_tasks=["evo-signature-caller-sync"],
                spec_patch={"max_rounds": 12},
            ),
            # Rejected: duplicate patch of s3
            crsi_mod.CandidateManifest(
                sample_id="s4",
                root_cause="Duplicate patch",
                rationale="r",
                what="Same max_rounds",
                predicted_tasks=["evo-signature-caller-sync"],
                spec_patch={"max_rounds": 12},
            ),
        ]
        screened = crsi_mod.screen_candidates(
            base,
            manifests,
            round_num=0,
            policy_model="local",
            domain="strata_coding_v1",
        )
        self.assertEqual(len(screened), 1)
        self.assertEqual(screened[0][0].sample_id, "s3")
        self.assertEqual(screened[0][1].max_rounds, 12)

    async def test_run_crsi_outer_loop_and_cross_model_continuation_without_held_out_leak(self):
        optimizer_prompts: list[str] = []

        async def fake_optimizer_chat(messages, **kwargs):
            blob = json.dumps(messages)
            optimizer_prompts.append(blob)
            sys_msg = messages[0]["content"]
            if "Harness Optimization Proposer" in sys_msg:
                return json.dumps(
                    {
                        "candidates": [
                            {
                                "sample_id": "s1",
                                "cited_problem_id": "",
                                "root_cause": "Insufficient caller audit after signature update",
                                "rationale": "Remind agent to grep all callers before verify",
                                "what": "Set max_rounds=12 and add caller-sync prompt clause",
                                "predicted_tasks": [
                                    "evo-signature-caller-sync",
                                    "evo-retry-backoff-bounds",
                                ],
                                "spec_patch": {
                                    "max_rounds": 12,
                                    "prompt_clauses": [
                                        "Grep every caller across workspace files whenever modifying a function signature."
                                    ],
                                },
                            }
                        ]
                    }
                )
            return json.dumps(
                {
                    "selected_sample": "s1",
                    "rationale": "Improves evolve score without regressions.",
                }
            )

        async def fake_rollout(task, spec, *, profile="local"):
            # Evolved spec (max_rounds >= 12) solves additional evolve AND held_out tasks
            improved = spec.max_rounds >= 12
            if task.split == "evolve":
                passed = task.id in {"evo-py-off-by-one", "evo-quoted-json-escape"} or (
                    improved and task.id == "evo-signature-caller-sync"
                )
            else:
                passed = task.id == "eval-py-rate-window" or (
                    improved
                    and task.id in {"eval-rename-symbol-3files", "eval-cache-ttl-memory-cap"}
                )
            return bench_mod.TaskOutcome(
                task_id=task.id,
                split=task.split,
                domain=task.domain,
                passed=passed,
                score=1.0 if passed else 0.0,
                reason="ok" if passed else "failed verifier",
                rounds_used=4,
            )

        cfg = crsi_mod.CRSIConfig(
            rounds=1,
            candidates_per_round=2,
            rollouts_per_task=1,
            condition="full_sim",
            policy_profile="local",
            optimizer_profile="local",
        )

        with (
            patch("app.agent.steve_crsi.chat_completion", new=AsyncMock(side_effect=fake_optimizer_chat)),
            patch("app.agent.steve_benchmark.run_single_task_rollout", new=AsyncMock(side_effect=fake_rollout)),
        ):
            summary = await crsi_mod.run_crsi(cfg)

        self.assertGreater(summary.evolve_after, summary.evolve_before)
        self.assertGreater(summary.held_out_after, summary.held_out_before)
        self.assertEqual(summary.final_harness.max_rounds, 12)
        self.assertEqual(len(summary.final_sim.problems), 1)
        self.assertEqual(
            summary.final_sim.problems[0].attempts[0].fixed,
            ["evo-signature-caller-sync"],
        )
        self.assertEqual(
            summary.final_sim.problems[0].attempts[0].missed,
            ["evo-retry-backoff-bounds"],
        )

        # Verify ZERO held-out task IDs ever appeared in any Proposer or Selector prompt!
        held_out_ids = {t.id for t in bench_mod.list_tasks("held_out")}
        for prompt_blob in optimizer_prompts:
            for hid in held_out_ids:
                self.assertNotIn(hid, prompt_blob)

        # Cross-model continuation: carry SIM from local -> steve
        carried_sim = sim_memory.carry_to_target(
            summary.final_sim,
            source_arm="local-stage1",
            source_domain="strata_coding_v1",
            source_policy_model=summary.policy_model,
            target_arm="steve-stage2",
            condition="full_sim",
        )
        self.assertIsNotNone(carried_sim.carried_from)
        self.assertEqual(len(carried_sim.problems), 1)


if __name__ == "__main__":
    unittest.main()
