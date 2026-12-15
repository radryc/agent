import json
import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import tools  # noqa: E402
from app.agent import sre_flow  # noqa: E402
from app.agent.turn_context import TurnContext, bind_turn_context  # noqa: E402


class FeatureFlagToolsTest(unittest.IsolatedAsyncioTestCase):
    async def test_flags_list_and_evaluate_direct(self):
        requests = []

        def handler(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if request.url.path == "/v1/flags":
                self.assertEqual(request.headers.get("authorization"), "Bearer flag-tok")
                return httpx.Response(
                    200,
                    json={
                        "version": 4,
                        "tenant": "default",
                        "partition": "checkout",
                        "flags": [{"key": "checkout.new", "variants": {"off": False, "on": True}, "defaultVariant": "off"}],
                    },
                )
            if request.url.path == "/v1/evaluate":
                body = json.loads(request.content)
                self.assertEqual(body["flagKey"], "checkout.new")
                self.assertEqual(body["partition"], "checkout")
                self.assertEqual(body["context"], {"user_id": "alice"})
                self.assertEqual(body["defaultValue"], False)
                return httpx.Response(
                    200,
                    json={"flagKey": "checkout.new", "variant": "on", "value": True, "reason": "PERCENTAGE"},
                )
            return httpx.Response(404, json={"error": "not found"})

        transport = httpx.MockTransport(handler)
        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        with (
            patch.object(tools.settings, "strata_flags_url", "http://flags.test"),
            patch.object(tools.settings, "strata_flags_token", "flag-tok"),
            patch.object(tools.settings, "strata_flags_tenant", "default"),
            patch("app.agent.tools.httpx.AsyncClient", side_effect=fake_client),
        ):
            listed = await tools.execute_tool("flags_list", {"partition": "checkout"})
            self.assertIn("checkout.new", listed)
            evaluated = await tools.execute_tool(
                "flags_evaluate",
                {
                    "flagKey": "checkout.new",
                    "partition": "checkout",
                    "context": '{"user_id":"alice"}',
                    "defaultValue": False,
                },
            )
            self.assertEqual(json.loads(evaluated)["value"], True)
        self.assertEqual([r.url.path for r in requests], ["/v1/flags", "/v1/evaluate"])

    async def test_flags_evaluate_falls_back_to_guardian(self):
        guardian = AsyncMock(
            return_value='{"flagKey":"checkout.new","value":false,"reason":"DEFAULT"}'
        )
        with (
            patch.object(tools.settings, "strata_flags_url", ""),
            patch("app.agent.tools._guardian_get", guardian),
        ):
            result = await tools.execute_tool(
                "flags_evaluate",
                {
                    "flagKey": "checkout.new",
                    "partition": "checkout",
                    "context": {"user_id": "alice"},
                    "defaultValue": False,
                },
            )
        self.assertEqual(json.loads(result)["reason"], "DEFAULT")
        path = guardian.await_args.args[0]
        self.assertTrue(path.startswith("/api/flags/evaluate?"))
        self.assertIn("flagKey=checkout.new", path)
        self.assertIn("partition=checkout", path)

    async def test_propose_kill_only_creates_approval_then_executes_when_approved(self):
        events = []

        async def emit(event):
            events.append(event)

        mutations = []

        def handler(request: httpx.Request) -> httpx.Response:
            mutations.append(request)
            if request.url.path == "/v1/flags/checkout.new/kill":
                body = json.loads(request.content)
                self.assertEqual(body["enabled"], True)
                self.assertEqual(body["actor"], "incident-agent")
                self.assertEqual(body["reason"], "checkout error spike")
                self.assertEqual(request.url.params["partition"], "checkout")
                return httpx.Response(
                    200,
                    json={"flag": {"key": "checkout.new", "killSwitch": True, "version": 5}},
                )
            return httpx.Response(404)

        transport = httpx.MockTransport(handler)

        real_client = httpx.AsyncClient

        def fake_client(*args, **kwargs):
            kwargs["transport"] = transport
            return real_client(*args, **kwargs)

        ctx = TurnContext(session_id="sess-flags", persona_id="otto", emit=emit)
        with (
            patch.object(tools.settings, "strata_flags_url", "http://flags.test"),
            patch.object(tools.settings, "strata_flags_token", "flag-tok"),
            patch.object(tools.settings, "strata_flags_tenant", "default"),
            patch("app.agent.tools.httpx.AsyncClient", side_effect=fake_client),
            patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock()),
            patch("app.agent.sre_flow.emit_step", new=AsyncMock()),
            bind_turn_context(ctx),
        ):
            proposal = await tools.execute_tool(
                "flags_propose_kill",
                {
                    "flagKey": "checkout.new",
                    "partition": "checkout",
                    "enabled": True,
                    "reason": "checkout error spike",
                    "actor": "incident-agent",
                },
            )
            # Proposal must not mutate the flag service.
            self.assertEqual(mutations, [])
            self.assertIn("proposal_id=", proposal)
            self.assertEqual(len(events), 1)
            event = events[0]
            self.assertEqual(event["type"], "approval_required")
            self.assertEqual(event["tool"], "flags_kill")
            self.assertNotIn("confirm", event["args"])

            # Rejected approvals are no-ops.
            rejected = await sre_flow.resolve_approval(event["id"], False, session_id="sess-flags")
            self.assertFalse(rejected["approved"])
            self.assertEqual(mutations, [])

        # A fresh proposal followed by explicit approval executes the flip.
        events.clear()
        with (
            patch.object(tools.settings, "strata_flags_url", "http://flags.test"),
            patch.object(tools.settings, "strata_flags_token", "flag-tok"),
            patch.object(tools.settings, "strata_flags_tenant", "default"),
            patch("app.agent.tools.httpx.AsyncClient", side_effect=fake_client),
            patch("app.agent.sre_flow.session_mgr.add_message", new=AsyncMock()),
            patch("app.agent.sre_flow.emit_step", new=AsyncMock()),
            bind_turn_context(ctx),
        ):
            await tools.execute_tool(
                "flags_propose_kill",
                {
                    "flagKey": "checkout.new",
                    "partition": "checkout",
                    "reason": "checkout error spike",
                    "actor": "incident-agent",
                },
            )
            approval_id = events[0]["id"]
            approved = await sre_flow.resolve_approval(
                approval_id, True, session_id="sess-flags"
            )
            self.assertTrue(approved["approved"])
            self.assertEqual(len(mutations), 1)
            self.assertEqual(mutations[0].method, "POST")
            self.assertEqual(mutations[0].url.path, "/v1/flags/checkout.new/kill")
            self.assertEqual(mutations[0].headers.get("authorization"), "Bearer flag-tok")

    async def test_internal_kill_tool_is_hidden_and_requires_confirmation(self):
        names = {tool["function"]["name"] for tool in tools.build_openai_tools()}
        self.assertIn("flags_propose_kill", names)
        self.assertNotIn("flags_kill", names)
        result = await tools.execute_tool(
            "flags_kill", {"flagKey": "checkout.new", "partition": "checkout"}
        )
        self.assertIn("approval", result.lower())


if __name__ == "__main__":
    unittest.main()
