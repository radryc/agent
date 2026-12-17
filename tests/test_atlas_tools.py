import json
import os
import sys
import unittest
from pathlib import Path
from unittest.mock import patch

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import tools  # noqa: E402


class AtlasToolsTest(unittest.IsolatedAsyncioTestCase):
    async def test_atlas_explain_and_simulate_are_read_only_http_tools(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.headers.get("authorization") != "Bearer atlas-tok":
                return httpx.Response(401, json={"error": "unauthorized"})
            if request.url.path == "/v1/plans/acme/prod/checkout":
                return httpx.Response(
                    200,
                    json={
                        "epoch": 4,
                        "workloadKey": "acme/prod/checkout",
                        "state": "SPILLING_ACTIVE",
                        "allocations": [{"pool": "gcp-spot", "targetReplicas": 3, "trafficWeight": 6000}],
                        "trace": {
                            "epoch": 4,
                            "trigger": "stockout",
                            "summary": "spilled to gcp",
                            "candidates": [
                                {"pool": "aws-eu", "accepted": False, "rejectionReason": "STOCKOUT_COOLDOWN"},
                                {"pool": "gcp-spot", "accepted": True, "totalScore": 0.02},
                            ],
                        },
                    },
                )
            if request.url.path == "/v1/decisions/acme/prod/checkout":
                self.assertEqual(request.url.params.get("epoch"), "4")
                return httpx.Response(200, json={"epoch": 4, "trigger": "stockout", "candidates": []})
            if request.url.path == "/v1/simulate":
                body = json.loads(request.content)
                self.assertEqual(body["tenant"], "acme")
                self.assertEqual(body["partition"], "prod")
                self.assertEqual(body["service"], "checkout")
                self.assertEqual(body["failPools"], ["aws-eu", "gcp-spot"])
                self.assertEqual(body["replicas"], 8)
                return httpx.Response(
                    200,
                    json={
                        "epoch": 5,
                        "workloadKey": "acme/prod/checkout",
                        "allocations": [],
                        "trace": {"epoch": 5, "trigger": "stockout", "candidates": [{"pool": "aws-eu", "accepted": False, "rejectionReason": "UNREACHABLE"}]},
                    },
                )
            return httpx.Response(404, json={"error": "not found"})

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        env = {"ATLAS_URL": "http://atlas.test", "ATLAS_TOKEN": "atlas-tok"}
        with (
            patch.dict(os.environ, env, clear=False),
            patch("app.agent.tools.httpx.AsyncClient", side_effect=fake_client),
        ):
            explained = await tools.execute_tool(
                "atlas_explain", {"tenant": "acme", "partition": "prod", "service": "checkout"}
            )
            payload = json.loads(explained)
            self.assertEqual(payload["epoch"], 4)
            self.assertEqual(payload["trace"]["candidates"][0]["rejectionReason"], "STOCKOUT_COOLDOWN")

            explained_epoch = await tools.execute_tool(
                "atlas_explain", {"workload": "acme/prod/checkout", "epoch": "4"}
            )
            self.assertEqual(json.loads(explained_epoch)["epoch"], 4)

            simulated = await tools.execute_tool(
                "atlas_simulate",
                {
                    "workload": "acme/prod/checkout",
                    "failPools": "aws-eu,gcp-spot",
                    "replicas": "8",
                },
            )
            sim = json.loads(simulated)
            self.assertEqual(sim["epoch"], 5)
            self.assertEqual(sim["trace"]["candidates"][0]["rejectionReason"], "UNREACHABLE")

        self.assertEqual(
            [r.url.path for r in requests],
            ["/v1/plans/acme/prod/checkout", "/v1/decisions/acme/prod/checkout", "/v1/simulate"],
        )
        self.assertEqual(requests[2].method, "POST")
        self.assertFalse(tools.get_skill("atlas_explain").mutating)
        self.assertFalse(tools.get_skill("atlas_simulate").mutating)

    async def test_atlas_tools_validate_workload_and_surface_errors(self):
        result = await tools.execute_tool("atlas_explain", {"partition": "prod"})
        self.assertIn("requires a workload", result)

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, text="atlas unavailable")

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with (
            patch.dict(os.environ, {"ATLAS_URL": "http://atlas.test"}, clear=False),
            patch("app.agent.tools.httpx.AsyncClient", side_effect=fake_client),
        ):
            result = await tools.execute_tool(
                "atlas_simulate", {"partition": "prod", "service": "checkout"}
            )
        self.assertIn("atlas HTTP 503", result)

    def test_atlas_tools_registered_in_openai_catalog(self):
        names = {t["function"]["name"] for t in tools.build_openai_tools()}
        self.assertIn("atlas_explain", names)
        self.assertIn("atlas_simulate", names)
