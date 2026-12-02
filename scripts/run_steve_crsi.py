#!/usr/bin/env python3
"""Operator CLI for Software Steve Continual RSI + Self-Improvement Memory (SIM).

Implements single-model RSI, cross-model continuation, unified multi-model
synthesis, and memory-condition ablations from arXiv:2611.18856v1.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import sim_memory  # noqa: E402
from app.agent import steve_benchmark  # noqa: E402
from app.agent import steve_crsi  # noqa: E402
from app.agent import steve_harness  # noqa: E402


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Run Continual Recursive Self-Improvement (CRSI + SIM) for Software Steve."
    )
    parser.add_argument(
        "--rounds", type=int, default=3, help="Number of CRSI rounds (default: 3)"
    )
    parser.add_argument(
        "--candidates",
        type=int,
        default=3,
        help="Candidate proposals per round k (default: 3)",
    )
    parser.add_argument(
        "--rollouts",
        type=int,
        default=1,
        help="Evaluation rollouts per benchmark task (default: 1)",
    )
    parser.add_argument(
        "--condition",
        choices=["full_sim", "problem_only", "harness_transfer", "cold_start"],
        default="full_sim",
        help="Transfer/memory condition from arXiv:2611.18856v1 §3.3 (default: full_sim)",
    )
    parser.add_argument(
        "--policy-profile",
        default="local",
        help="LLM profile executing benchmark tasks: local, steve, fallback, provider:<name>",
    )
    parser.add_argument(
        "--unified-profiles",
        default="",
        help="Comma-separated profiles for unified multi-model synthesis (§4.3.3 S2)",
    )
    parser.add_argument(
        "--optimizer-profile",
        default="",
        help="LLM profile for Proposer & Selector (defaults to --policy-profile)",
    )
    parser.add_argument(
        "--harness-in",
        default="",
        help="Optional starting HarnessSpec JSON path (defaults to active steve_harness_path)",
    )
    parser.add_argument(
        "--sim-in",
        default="",
        help="Optional starting SIM JSON path (defaults to active steve_sim_path)",
    )
    parser.add_argument(
        "--carry-from",
        default="",
        help="Source arm label when continuing across a model/domain shift (sets carried_from)",
    )
    parser.add_argument(
        "--target-arm",
        default="target-crsi",
        help="Target arm label recorded in SIM carried_from",
    )
    parser.add_argument(
        "--harness-out",
        default="",
        help="Output path to write evolved HarnessSpec JSON",
    )
    parser.add_argument(
        "--sim-out",
        default="",
        help="Output path to write updated SIM JSON",
    )
    parser.add_argument(
        "--save-active",
        action="store_true",
        help="Persist evolved HarnessSpec and SIM to the active runtime paths",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify benchmark seed files, frozen verifiers, active HarnessSpec, and SIM without calling LLMs",
    )
    parser.add_argument(
        "--inspect-sim",
        action="store_true",
        help="Print active HarnessSpec and SIM summary as JSON and exit",
    )
    return parser


def _run_dry_check() -> int:
    evolve = steve_benchmark.list_tasks("evolve")
    held_out = steve_benchmark.list_tasks("held_out")
    overlap = {t.id for t in evolve} & {t.id for t in held_out}
    if overlap:
        print(f"ERROR: split overlap detected: {overlap}", file=sys.stderr)
        return 1

    # Confirm every seed state fails its frozen verifier prior to Steve's fix
    seed_passes: list[str] = []
    for task in (*evolve, *held_out):
        ok, _reason = task.verifier(dict(task.seed_files))
        if ok:
            seed_passes.append(task.id)
    if seed_passes:
        print(
            f"ERROR: benchmark seed files unexpectedly pass verifier before editing: {seed_passes}",
            file=sys.stderr,
        )
        return 1

    spec = steve_harness.load_harness_spec()
    record = sim_memory.load_sim_record()
    print(
        json.dumps(
            {
                "status": "ok",
                "evolve_tasks": [t.id for t in evolve],
                "held_out_tasks": [t.id for t in held_out],
                "active_harness_version": spec.version,
                "sim_problems": len(record.problems),
            },
            indent=2,
        )
    )
    return 0


async def _async_main(args: argparse.Namespace) -> int:
    if args.inspect_sim:
        spec = steve_harness.load_harness_spec(args.harness_in or None)
        record = sim_memory.load_sim_record(args.sim_in or None)
        print(
            json.dumps(
                {
                    "harness": spec.model_dump(),
                    "sim": sim_memory.sim_summary(record),
                },
                indent=2,
            )
        )
        return 0

    if args.dry_run:
        return _run_dry_check()

    start_spec = steve_harness.load_harness_spec(args.harness_in or None)
    start_sim = sim_memory.load_sim_record(args.sim_in or None)
    if args.carry_from:
        start_sim = sim_memory.carry_to_target(
            start_sim,
            source_arm=args.carry_from,
            source_domain=start_spec.evolved_on_domain or "strata_coding_v1",
            source_policy_model=start_spec.evolved_with_model or "source",
            target_arm=args.target_arm,
            condition=args.condition,
        )

    unified = [p.strip() for p in args.unified_profiles.split(",") if p.strip()] or None
    cfg = steve_crsi.CRSIConfig(
        rounds=max(0, args.rounds),
        candidates_per_round=max(1, args.candidates),
        rollouts_per_task=max(1, args.rollouts),
        condition=args.condition,
        policy_profile=args.policy_profile,
        optimizer_profile=args.optimizer_profile or args.policy_profile,
        multi_model_profiles=unified,
    )

    summary = await steve_crsi.run_crsi(
        cfg, starting_harness=start_spec, starting_sim=start_sim
    )

    if args.harness_out:
        steve_harness.save_harness_spec(summary.final_harness, args.harness_out)
    if args.sim_out:
        sim_memory.save_sim_record(summary.final_sim, args.sim_out)
    if args.save_active:
        steve_harness.save_harness_spec(summary.final_harness)
        sim_memory.save_sim_record(summary.final_sim)

    print(
        json.dumps(
            {
                "condition": summary.condition,
                "policy_model": summary.policy_model,
                "initial_version": summary.initial_harness.version,
                "final_version": summary.final_harness.version,
                "evolve_before": summary.evolve_before,
                "evolve_after": summary.evolve_after,
                "held_out_before": summary.held_out_before,
                "held_out_after": summary.held_out_after,
                "held_out_delta": summary.held_out_delta,
                "sim_problems": len(summary.final_sim.problems),
                "rounds": [r.__dict__ for r in summary.rounds],
            },
            indent=2,
        )
    )
    return 0


def main() -> int:
    parser = _build_parser()
    args = parser.parse_args()
    return asyncio.run(_async_main(args))


if __name__ == "__main__":
    raise SystemExit(main())
