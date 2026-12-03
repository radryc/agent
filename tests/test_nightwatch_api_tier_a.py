import asyncio
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.config import settings  # noqa: E402
from app.nightwatch import api as nw_api  # noqa: E402
from app.nightwatch import main as nw_main  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.nightwatch.investigator import (  # noqa: E402
    Candidate,
    EvidenceDraft,
    InvestigationResult,
)
from app.nightwatch.api import configure, router  # noqa: E402
from app.nightwatch.store import NightwatchStore  # noqa: E402


class FakeInvestigator:
    def __init__(self, result=None, fail=False, timeout=False):
        self.result = result or InvestigationResult(
            summary="s",
            root_cause_partition="p",
            root_cause_service="p.api",
            confidence=0.9,
            recommended_action="restart",
            recommendation_target="p.api",
            rationale="r",
            cross_partition=False,
        )
        self.fail = fail
        self.timeout = timeout
        self.calls = 0

    async def investigate(self, incident, alerts, *, evidence_prefix="ev"):
        self.calls += 1
        if self.timeout:
            raise asyncio.TimeoutError()
        if self.fail:
            raise RuntimeError("boom")
        return self.result


class ApiCase(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp = tempfile.NamedTemporaryFile(suffix=".db", delete=False)
        self.tmp.close()
        self.store = NightwatchStore(f"sqlite+aiosqlite:///{self.tmp.name}")
        await self.store.init()
        self._saved_token = settings.nightwatch_proxy_token
        settings.nightwatch_proxy_token = ""
        configure(self.store)
        app = FastAPI()
        app.include_router(router)
        self.client = TestClient(app)

    async def asyncTearDown(self):
        settings.nightwatch_proxy_token = self._saved_token
        await self.store.close()
        Path(self.tmp.name).unlink(missing_ok=True)

    async def _incident(self, partition="p"):
        inc = await self.store.create_incident(
            partition=partition,
            correlation_key=f"{partition}/svc",
            title="T",
            severity="warning",
        )
        await self.store.upsert_assignment(partition, True)
        return inc


class ApiHealthAndAuthTest(ApiCase):
    async def test_health_endpoints(self):
        health = self.client.get("/v1/health")
        self.assertEqual(health.status_code, 200)
        self.assertTrue(health.json()["store_ready"])
        self.assertEqual(self.client.get("/healthz").json()["status"], "ok")
        self.assertTrue(self.client.get("/ready").json()["store"])

    async def test_authorization_token(self):
        settings.nightwatch_proxy_token = "secret"
        self.assertEqual(self.client.get("/v1/overview").status_code, 401)
        self.assertEqual(
            self.client.get(
                "/v1/overview", headers={"x-nightwatch-token": "secret"}
            ).status_code,
            200,
        )

    async def test_require_store_503(self):
        configure(None)
        self.assertEqual(self.client.get("/v1/overview").status_code, 503)


class InvestigateEndpointTest(ApiCase):
    async def test_investigator_not_configured(self):
        configure(self.store, None)
        response = self.client.post(
            "/v1/investigations", json={"incident": {"partition": "p"}}
        )
        self.assertEqual(response.status_code, 503)

    async def test_invalid_json_and_payload(self):
        configure(self.store, FakeInvestigator())
        bad = self.client.post(
            "/v1/investigations",
            content="not json",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(bad.status_code, 400)

        wrong = self.client.post(
            "/v1/investigations", json={"incident": [], "alerts": {}}
        )
        self.assertEqual(wrong.status_code, 400)

        missing = self.client.post(
            "/v1/investigations", json={"incident": {}, "alerts": []}
        )
        self.assertEqual(missing.status_code, 400)

    async def test_scope_denied(self):
        configure(self.store, FakeInvestigator())
        response = self.client.post(
            "/v1/investigations",
            json={"incident": {"partition": "p"}, "alerts": []},
            headers={"x-nightwatch-partition-access": "other"},
        )
        self.assertEqual(response.status_code, 403)

    async def test_timeout(self):
        configure(self.store, FakeInvestigator(timeout=True))
        response = self.client.post(
            "/v1/investigations",
            json={
                "incident": {"partition": "p"},
                "alerts": [],
                "deadlineSeconds": "bad",
            },
        )
        self.assertEqual(response.status_code, 504)

    async def test_success(self):
        configure(self.store, FakeInvestigator())
        response = self.client.post(
            "/v1/investigations",
            json={
                "incident": {"partition": "p", "id": "i"},
                "alerts": [{"alertname": "A"}],
                "deadlineSeconds": 10,
            },
            headers={"x-nightwatch-partition-access": "p,other"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["root_cause_service"], "p.api")


class ReadEndpointsTest(ApiCase):
    async def test_overview_with_scope(self):
        await self._incident("p")
        await self._incident("other")
        response = self.client.get(
            "/v1/overview", headers={"x-nightwatch-partition-access": "p"}
        )
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["assignments"], 1)
        self.assertEqual(body["open_incidents"], 1)

        none = self.client.get(
            "/v1/overview", headers={"x-nightwatch-partition-access": "__none__"}
        )
        self.assertEqual(none.json()["open_incidents"], 0)

    async def test_brief_and_invalid_since(self):
        await self._incident("p")
        ok = self.client.get("/v1/brief")
        self.assertEqual(ok.status_code, 200)
        self.assertEqual(ok.json()["counts"]["incidents"], 1)
        bad = self.client.get("/v1/brief?since=not-a-date")
        self.assertEqual(bad.status_code, 400)

    async def test_assignments_and_incidents(self):
        inc = await self._incident("p")
        assignments = self.client.get("/v1/assignments").json()["assignments"]
        self.assertEqual(len(assignments), 1)
        incidents = self.client.get("/v1/incidents?status=open&partition=p&limit=10")
        self.assertEqual(incidents.status_code, 200)
        self.assertEqual(len(incidents.json()["incidents"]), 1)
        denied = self.client.get(
            "/v1/incidents", headers={"x-nightwatch-partition-access": "other"}
        )
        self.assertEqual(denied.json()["incidents"], [])
        self.assertEqual(
            self.client.get(
                f"/v1/incidents/{inc['id']}",
                headers={"x-nightwatch-partition-access": "p"},
            ).status_code,
            200,
        )

    async def test_incident_not_found_and_denied(self):
        self.assertEqual(self.client.get("/v1/incidents/missing").status_code, 404)
        inc = await self._incident("p")
        denied = self.client.get(
            f"/v1/incidents/{inc['id']}",
            headers={"x-nightwatch-partition-access": "other"},
        )
        self.assertEqual(denied.status_code, 404)

    async def test_activity(self):
        inc = await self._incident("p")
        await self.store.append_event(
            incident_id=inc["id"], type="alert.firing", summary="fired"
        )
        response = self.client.get("/v1/activity?limit=10")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["activity"])
        self.assertEqual(
            self.client.get("/v1/activity?since=bad").status_code, 400
        )


class ReinvestigateTest(ApiCase):
    async def test_not_found(self):
        configure(self.store, FakeInvestigator())
        self.assertEqual(
            self.client.post("/v1/incidents/missing/reinvestigate").status_code, 404
        )

    async def test_worker_path(self):
        inc = await self._incident("p")
        worker = MagicMock()
        worker._maybe_investigate = AsyncMock(return_value={"id": inc["id"], "updated": True})
        configure(self.store, None, worker=worker)
        response = self.client.post(f"/v1/incidents/{inc['id']}/reinvestigate")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["updated"])

        worker._maybe_investigate = AsyncMock(return_value=None)
        response2 = self.client.post(f"/v1/incidents/{inc['id']}/reinvestigate")
        self.assertEqual(response2.status_code, 200)
        self.assertEqual(response2.json()["id"], inc["id"])

    async def test_investigator_path(self):
        inc = await self._incident("p")
        result = InvestigationResult(
            summary="s",
            root_cause_partition="p",
            root_cause_service="p.api",
            confidence=0.9,
            recommended_action="restart",
            recommendation_target="p.api",
            rationale="r",
            cross_partition=True,
            evidence=[
                EvidenceDraft(
                    "metric", "up", datetime.utcnow(), datetime.utcnow(), "1 series", "h", "doctor"
                )
            ],
            candidates=[Candidate("billing", "billing.pay", 0.9, 0.9, "r")],
            escalate=True,
            escalation_target="billing",
            escalation_reason="cross",
            causal_chain=[{"stage": "root_cause"}],
            correlated_timeline=[{"ts": "t"}],
            change_correlations=[{"intent": "app"}],
            slo_impacts=[{"slo_id": "s"}],
            golden_signals=[{"signal": "latency"}],
            evidence_ids=["ev-1"],
            deep_links=[{"label": "x"}],
        )
        configure(self.store, FakeInvestigator(result))
        response = self.client.post(f"/v1/incidents/{inc['id']}/reinvestigate")
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["handoff_status"], "handed_off")
        self.assertEqual(body["escalation_status"], "recommended")

    async def test_no_worker_no_investigator(self):
        inc = await self._incident("p")
        configure(self.store, None)
        self.assertEqual(
            self.client.post(f"/v1/incidents/{inc['id']}/reinvestigate").status_code,
            503,
        )


class ImprovementSessionTest(ApiCase):
    async def _improvement(self):
        inc = await self._incident("p")
        improvement, _ = await self.store.add_improvement(
            incident_id=inc["id"],
            title="Add metric",
            category="metrics",
            rationale="r",
            proposed_change="c",
        )
        return inc, improvement

    async def test_validation(self):
        inc, improvement = await self._improvement()
        bad_json = self.client.post(
            f"/v1/incidents/{inc['id']}/improvements/{improvement['id']}/session",
            content="bad",
            headers={"content-type": "application/json"},
        )
        self.assertEqual(bad_json.status_code, 400)
        no_session = self.client.post(
            f"/v1/incidents/{inc['id']}/improvements/{improvement['id']}/session",
            json={},
        )
        self.assertEqual(no_session.status_code, 400)
        missing = self.client.post(
            f"/v1/incidents/{inc['id']}/improvements/missing/session",
            json={"session_id": "s"},
        )
        self.assertEqual(missing.status_code, 404)
        wrong_incident = self.client.post(
            f"/v1/incidents/other/improvements/{improvement['id']}/session",
            json={"session_id": "s"},
        )
        self.assertEqual(wrong_incident.status_code, 404)

    async def test_success(self):
        inc, improvement = await self._improvement()
        response = self.client.post(
            f"/v1/incidents/{inc['id']}/improvements/{improvement['id']}/session",
            json={"session_id": "sess-1"},
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["session_id"], "sess-1")


class MainLifespanTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved_enabled = nw_main.settings.nightwatch_enabled
        self._saved_mode = nw_main.settings.nightwatch_mode

    def tearDown(self):
        nw_main.settings.nightwatch_enabled = self._saved_enabled
        nw_main.settings.nightwatch_mode = self._saved_mode

    def _patches(self):
        store = MagicMock()
        store.init = AsyncMock()
        store.close = AsyncMock()
        guardian = MagicMock()
        guardian.close = AsyncMock()
        doctor = MagicMock()
        doctor.close = AsyncMock()
        return dict(
            NightwatchStore=MagicMock(return_value=store),
            GuardianClient=MagicMock(return_value=guardian),
            DoctorClient=MagicMock(return_value=doctor),
            Investigator=MagicMock(return_value=MagicMock()),
            NightwatchWorker=MagicMock(return_value=MagicMock()),
            configure=MagicMock(),
            worker_loop=AsyncMock(side_effect=lambda *_: asyncio.sleep(3600)),
            assess=MagicMock(),
            assess_with_flow=MagicMock(),
        )

    async def test_lifespan_enabled(self):
        nw_main.settings.nightwatch_enabled = True
        nw_main.settings.nightwatch_mode = "shadow"
        app = MagicMock()
        patches = self._patches()
        with patch.multiple(nw_main, **patches):
            async with nw_main.lifespan(app):
                await asyncio.sleep(0)
                self.assertEqual(nw_main.state.mode, "shadow")
                self.assertTrue(nw_main.state.enabled)
            patches["worker_loop"].assert_awaited()
            patches["configure"].assert_called_once()
            patches["NightwatchStore"].return_value.init.assert_awaited()
            patches["GuardianClient"].return_value.close.assert_awaited()

    async def test_lifespan_disabled_and_warns_on_non_shadow(self):
        nw_main.settings.nightwatch_enabled = False
        nw_main.settings.nightwatch_mode = "active"
        app = MagicMock()
        patches = self._patches()
        with patch.multiple(nw_main, **patches):
            async with nw_main.lifespan(app):
                self.assertFalse(nw_main.state.enabled)
                self.assertEqual(nw_main.state.mode, "shadow")
        patches["worker_loop"].assert_not_awaited()

    async def test_lifespan_prefers_flow_assessor(self):
        nw_main.settings.nightwatch_enabled = False
        nw_main.settings.nightwatch_mode = "shadow"
        patches = self._patches()
        with patch.multiple(nw_main, **patches), patch.object(
            nw_main, "runtime_bool", return_value=True
        ):
            async with nw_main.lifespan(MagicMock()):
                pass
        kwargs = patches["Investigator"].call_args.kwargs
        self.assertIs(kwargs["assessor"], patches["assess_with_flow"])


if __name__ == "__main__":
    unittest.main()
