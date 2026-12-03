import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.nightwatch import main as nw_main  # noqa: E402
from app.nightwatch import worker as worker_mod  # noqa: E402
from app.nightwatch.api import configure, router  # noqa: E402
from app.nightwatch.guardian import NightwatchUpstreamError  # noqa: E402
from app.nightwatch.investigator import (  # noqa: E402
    Candidate,
    EvidenceDraft,
    ImprovementDraft,
    InvestigationResult,
)
from app.nightwatch.store import NightwatchStore  # noqa: E402
from app.nightwatch.worker import NightwatchWorker  # noqa: E402


class FakeGuardian:
    def __init__(self, partitions=None, fail=False):
        self._partitions = partitions or []
        self._fail = fail

    async def list_partitions(self):
        if self._fail:
            raise RuntimeError("guardian down")
        return self._partitions


class FakeDoctor:
    def __init__(self, alerts=None, fail=False):
        self._alerts = alerts or []
        self._fail = fail

    async def alerts(self, partition):
        if self._fail:
            raise RuntimeError("doctor down")
        return self._alerts


class FakeInvestigator:
    def __init__(self, result=None, fail=False):
        self.result = result or InvestigationResult(
            summary="ok",
            root_cause_partition="p",
            root_cause_service="p.api",
            confidence=0.9,
            recommended_action="restart",
            recommendation_target="p.api",
            rationale="r",
            cross_partition=False,
        )
        self.fail = fail
        self.calls = 0

    async def investigate(self, incident, alerts, *, evidence_prefix="ev"):
        self.calls += 1
        if self.fail:
            raise RuntimeError("investigation failed")
        return self.result


def _alert(**overrides):
    base = {
        "fingerprint": "fp-1",
        "partition": "p",
        "labels": {
            "alertname": "HighError",
            "service": "p.api",
            "severity": "warning",
        },
        "annotations": {"summary": "errors"},
        "status": "firing",
        "severity": "warning",
    }
    base.update(overrides)
    return base


class StoreCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = NightwatchStore(f"sqlite+aiosqlite:///{self.tmp.name}")
        await self.store.init()

    async def asyncTearDown(self):
        await self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)


class WorkerRunOnceTest(StoreCase):
    async def test_no_assignments(self):
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        await worker.run_once()
        self.assertGreaterEqual(worker_mod.state.iterations, 1)

    async def test_poll_failure_records_error_and_run_once_raises_on_sync_failure(self):
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        with patch.object(worker, "sync_assignments", AsyncMock(side_effect=RuntimeError("boom"))):
            with self.assertRaises(RuntimeError):
                await worker.run_once()
        self.assertEqual(worker_mod.state.last_error, "boom")

        guardian = FakeGuardian([{"name": "p", "labels": {"nightwatch.strata.io/enabled": "true"}}])
        worker2 = NightwatchWorker(self.store, guardian, FakeDoctor(fail=True), FakeInvestigator())
        await worker2.run_once()
        self.assertIn("p:", worker_mod.state.last_error)

    async def test_cleanup_runs_once_per_hour(self):
        guardian = FakeGuardian([{"name": "p", "labels": {"nightwatch.strata.io/enabled": "true"}}])
        worker = NightwatchWorker(self.store, guardian, FakeDoctor([]), FakeInvestigator())
        with patch.object(self.store, "cleanup", AsyncMock(return_value=2)) as cleanup:
            await worker.run_once()
            await worker.run_once()
        self.assertEqual(cleanup.await_count, 1)
        self.assertIsNotNone(worker._last_cleanup)


class WorkerPollTest(StoreCase):
    async def test_poll_closes_resolved_and_skips_non_firing(self):
        inc = await self.store.create_incident(
            partition="p", correlation_key="p/p.api", title="T", severity="warning"
        )
        await self.store.upsert_alert(
            inc["id"],
            {"fingerprint": "old", "status": "resolved", "alertname": "A"},
        )
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor([]), FakeInvestigator())
        await worker.poll_partition("p")
        detail = await self.store.get_incident(inc["id"])
        self.assertEqual(detail["status"], "resolved")

        worker2 = NightwatchWorker(
            self.store,
            FakeGuardian([]),
            FakeDoctor([_alert(status="resolved", fingerprint="new")]),
            FakeInvestigator(),
        )
        await worker2.poll_partition("p")
        incidents = await self.store.list_incidents(partition="p")
        self.assertEqual(len(incidents), 1)
        self.assertEqual(incidents[0]["status"], "resolved")

    async def test_attached_alert_severity_increase_and_investigation(self):
        inc = await self.store.create_incident(
            partition="p", correlation_key="p/p.api", title="T", severity="warning"
        )
        await self.store.upsert_alert(
            inc["id"],
            {"fingerprint": "fp-1", "status": "firing", "alertname": "A"},
        )
        await self.store.update_incident(
            inc["id"], last_investigated_at=datetime.utcnow() - timedelta(hours=1)
        )
        investigator = FakeInvestigator()
        worker = NightwatchWorker(
            self.store,
            FakeGuardian([]),
            FakeDoctor(
                [
                    _alert(
                        fingerprint="fp-2",
                        severity="critical",
                        labels={
                            "alertname": "HighError",
                            "service": "p.api",
                            "severity": "critical",
                        },
                    )
                ]
            ),
            investigator,
        )
        await worker.poll_partition("p")
        detail = await self.store.get_incident(inc["id"])
        types = [e["type"] for e in detail["events"]]
        self.assertIn("alert.attached", types)
        self.assertEqual(detail["severity"], "critical")
        self.assertGreaterEqual(investigator.calls, 1)

    async def test_urgent_debounce_skips_recent(self):
        inc = await self.store.create_incident(
            partition="p", correlation_key="p/p.api", title="T", severity="warning"
        )
        await self.store.upsert_alert(
            inc["id"],
            {"fingerprint": "fp-1", "status": "firing", "alertname": "A"},
        )
        await self.store.update_incident(
            inc["id"], last_investigated_at=datetime.utcnow()
        )
        investigator = FakeInvestigator()
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), investigator)
        result = await worker._maybe_investigate(inc["id"], urgent=True)
        self.assertIsNone(result)
        self.assertEqual(investigator.calls, 0)

    async def test_maybe_investigate_missing_status_and_invalid_timestamp(self):
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        self.assertIsNone(await worker._maybe_investigate("missing"))

        inc = await self.store.create_incident(
            partition="p", correlation_key="p/p.api", title="T", severity="warning"
        )
        await self.store.update_incident(inc["id"], status="resolved")
        self.assertIsNone(await worker._maybe_investigate(inc["id"]))

        inc2 = await self.store.create_incident(
            partition="p", correlation_key="p/p2", title="T2", severity="warning"
        )
        result = await worker._maybe_investigate(inc2["id"])
        self.assertIsNotNone(result)


class WorkerInvestigationTest(StoreCase):
    async def _incident(self):
        inc = await self.store.create_incident(
            partition="p", correlation_key="p/p.api", title="T", severity="warning"
        )
        await self.store.upsert_alert(
            inc["id"],
            {"fingerprint": "fp-1", "status": "firing", "alertname": "A"},
        )
        return inc

    async def test_investigation_success_with_improvements_and_evidence(self):
        inc = await self._incident()
        result = InvestigationResult(
            summary="done",
            root_cause_partition="p",
            root_cause_service="p.api",
            confidence=0.9,
            recommended_action="restart",
            recommendation_target="p.api",
            rationale="r",
            cross_partition=False,
            evidence=[
                EvidenceDraft(
                    "metric", "up", None, None, "1 series", "h", "doctor", id="ev-1"
                )
            ],
            candidates=[Candidate("p", "p.api", 0.9, 0.9, "r")],
            improvements=[
                ImprovementDraft("Add metric", "metrics", "r", "c", "t", 0.7)
            ],
            escalate=True,
            escalation_target="p",
            escalation_reason="low",
        )
        investigator = FakeInvestigator(result)
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), investigator)
        out = await worker._maybe_investigate(inc["id"], force=True)
        self.assertIsNotNone(out)
        detail = await self.store.get_incident(inc["id"])
        types = [e["type"] for e in detail["events"]]
        self.assertIn("improvement.suggested", types)
        self.assertIn("finding.local", types)
        self.assertIn("escalation.recommended", types)
        self.assertEqual(detail["escalation_status"], "recommended")
        self.assertEqual(len(detail["evidence"]), 1)

    async def test_investigation_cross_partition_and_no_escalation(self):
        inc = await self._incident()
        result = InvestigationResult(
            summary="done",
            root_cause_partition="billing",
            root_cause_service="billing.pay",
            confidence=0.9,
            recommended_action="handoff",
            recommendation_target="billing.pay",
            rationale="r",
            cross_partition=True,
        )
        worker = NightwatchWorker(
            self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator(result)
        )
        await worker._maybe_investigate(inc["id"], force=True)
        detail = await self.store.get_incident(inc["id"])
        types = [e["type"] for e in detail["events"]]
        self.assertIn("finding.cross_partition", types)
        self.assertNotIn("escalation.recommended", types)
        self.assertEqual(detail["handoff_status"], "handed_off")

    async def test_investigation_failure_escalates(self):
        inc = await self._incident()
        worker = NightwatchWorker(
            self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator(fail=True)
        )
        out = await worker._maybe_investigate(inc["id"], force=True)
        self.assertIsNotNone(out)
        detail = await self.store.get_incident(inc["id"])
        self.assertIn("investigation failed", detail["investigation_error"])
        self.assertEqual(detail["escalation_status"], "recommended")
        types = [e["type"] for e in detail["events"]]
        self.assertIn("investigation.failed", types)
        self.assertIn("escalation.recommended", types)


class WorkerEscalationAndCorrelationTest(StoreCase):
    async def test_escalate_stale_escalates_old_incident(self):
        old = await self.store.create_incident(
            partition="p", correlation_key="p/old", title="old", severity="warning"
        )
        await self.store.update_incident(
            old["id"], started_at=datetime.utcnow() - timedelta(hours=2)
        )
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        await worker._escalate_stale("p")
        old_detail = await self.store.get_incident(old["id"])
        self.assertEqual(old_detail["escalation_status"], "recommended")
        self.assertIn(
            "escalation.recommended",
            [e["type"] for e in old_detail["events"]],
        )

    async def test_escalate_stale_skips_ineligible_incidents(self):
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        incidents = [
            {"id": "r", "status": "resolved"},
            {"id": "f", "status": "failed"},
            {"id": "already", "status": "open", "escalation_status": "recommended"},
            {"id": "nostart", "status": "open", "started_at": None},
            {"id": "bad", "status": "open", "started_at": "not-a-date"},
            {
                "id": "recent",
                "status": "open",
                "started_at": datetime.utcnow(),
            },
        ]
        store = MagicMock()
        store.list_incidents = AsyncMock(return_value=incidents)
        store.update_incident = AsyncMock()
        store.append_event = AsyncMock()
        worker.store = store
        await worker._escalate_stale("p")
        store.update_incident.assert_not_awaited()
        store.append_event.assert_not_awaited()

    async def test_correlate_related_incidents(self):
        inc_a = await self.store.create_incident(
            partition="orders", correlation_key="orders/a", title="a", severity="warning"
        )
        inc_b = await self.store.create_incident(
            partition="checkout", correlation_key="checkout/b", title="b", severity="warning"
        )
        resolved = await self.store.create_incident(
            partition="p", correlation_key="p/r", title="r", severity="warning"
        )
        await self.store.update_incident(resolved["id"], status="resolved")
        await self.store.update_incident(
            inc_a["id"], root_cause_partition="billing", root_cause_service="billing.api"
        )
        result = InvestigationResult(
            summary="s",
            root_cause_partition="billing",
            root_cause_service="billing.api",
            confidence=0.9,
            recommended_action="handoff",
            recommendation_target="billing.api",
            rationale="r",
            cross_partition=True,
        )
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        incident_b = await self.store.get_incident(inc_b["id"])
        await worker._correlate_related_incidents(inc_b["id"], incident_b, result)
        detail_b = await self.store.get_incident(inc_b["id"])
        self.assertIn(inc_a["id"], detail_b["related_incident_ids"])
        self.assertIn(
            "incident.correlated",
            [e["type"] for e in detail_b["events"]],
        )

        # No root-cause partition -> early return.
        await worker._correlate_related_incidents(
            inc_b["id"], detail_b, InvestigationResult(
                summary="s", root_cause_partition="", root_cause_service="",
                confidence=0.1, recommended_action="none",
                recommendation_target="", rationale="", cross_partition=False,
            )
        )

    async def test_close_resolved_only_when_all_alerts_resolved(self):
        inc = await self.store.create_incident(
            partition="p", correlation_key="p/a", title="a", severity="warning"
        )
        await self.store.upsert_alert(
            inc["id"], {"fingerprint": "f1", "status": "firing", "alertname": "A"}
        )
        worker = NightwatchWorker(self.store, FakeGuardian([]), FakeDoctor(), FakeInvestigator())
        await worker._close_resolved_incidents("p")
        self.assertEqual((await self.store.get_incident(inc["id"]))["status"], "open")

        no_alerts = await self.store.create_incident(
            partition="p", correlation_key="p/empty", title="e", severity="warning"
        )
        await worker._close_resolved_incidents("p")
        self.assertEqual((await self.store.get_incident(no_alerts["id"]))["status"], "open")

    def test_title_and_summary(self):
        self.assertEqual(worker_mod.NightwatchWorker._title({"alertname": "A"}), "A")
        self.assertEqual(
            worker_mod.NightwatchWorker._title({"alertname": "A", "service": "s"}),
            "A · s",
        )
        self.assertEqual(
            worker_mod.NightwatchWorker._summary({"annotations": {"description": "d"}}), "d"
        )
        self.assertEqual(
            worker_mod.NightwatchWorker._summary({"alertname": "A", "partition": "p"}),
            "A on p",
        )


class WorkerLoopTest(unittest.IsolatedAsyncioTestCase):
    async def test_worker_loop_runs_and_propagates_cancel(self):
        worker = MagicMock()
        worker.run_once = AsyncMock()
        sleeps = []

        async def fake_sleep(interval):
            sleeps.append(interval)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError()

        with patch.object(worker_mod.asyncio, "sleep", fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await worker_mod.worker_loop(worker)
        self.assertGreaterEqual(worker.run_once.await_count, 2)

    async def test_worker_loop_swallows_failures(self):
        worker = MagicMock()
        worker.run_once = AsyncMock(side_effect=RuntimeError("boom"))
        sleeps = []

        async def fake_sleep(interval):
            sleeps.append(interval)
            if len(sleeps) >= 2:
                raise asyncio.CancelledError()

        with patch.object(worker_mod.asyncio, "sleep", fake_sleep):
            with self.assertRaises(asyncio.CancelledError):
                await worker_mod.worker_loop(worker)
        self.assertGreaterEqual(worker.run_once.await_count, 2)


if __name__ == "__main__":
    unittest.main()
