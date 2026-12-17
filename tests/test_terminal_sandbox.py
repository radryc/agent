import importlib.util
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
from urllib.parse import urlsplit

import httpx
import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.api import agent as agent_api  # noqa: E402
from app.api import chat as chat_api  # noqa: E402
from app.auth.api_auth import AuthPrincipal  # noqa: E402
from app.terminal import exec as exec_mod  # noqa: E402
from app.terminal import policy as policy_mod  # noqa: E402


def _load_sandbox_module():
    spec = importlib.util.spec_from_file_location(
        "lagent_sandbox_app",
        str(REPO_ROOT / "sandbox" / "app.py"),
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["lagent_sandbox_app"] = module
    spec.loader.exec_module(module)
    return module


class DoctorPolicyTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        policy_mod.clear_policy_cache()
        self._orig = {
            "enabled": config.settings.agent_terminal_enabled,
            "doctor_url": config.settings.doctor_query_url,
            "ro_url": config.settings.agent_terminal_sandbox_ro_url,
            "rw_url": config.settings.agent_terminal_sandbox_rw_url,
            "sandbox_url": config.settings.agent_terminal_sandbox_url,
            "proxy_url": config.settings.agent_terminal_egress_proxy_url,
            "proxy_secret": config.settings.agent_terminal_egress_proxy_secret,
            "allow_api_token": config.settings.agent_terminal_allow_api_token,
            "admin_fallback": config.settings.agent_terminal_doctor_admin_fallback,
            "cache_ttl": config.settings.agent_terminal_policy_cache_ttl,
        }
        config.settings.agent_terminal_enabled = True
        config.settings.doctor_query_url = "http://doctor.test:18080"
        config.settings.agent_terminal_sandbox_ro_url = "http://sandbox-ro:8098"
        config.settings.agent_terminal_sandbox_rw_url = "http://sandbox-rw:8099"
        config.settings.agent_terminal_sandbox_url = ""
        config.settings.agent_terminal_egress_proxy_url = "http://egress-proxy:3128"
        config.settings.agent_terminal_egress_proxy_secret = "proxy-secret-123"
        config.settings.agent_terminal_allow_api_token = True
        config.settings.agent_terminal_doctor_admin_fallback = True
        config.settings.agent_terminal_policy_cache_ttl = 30.0

    def tearDown(self):
        policy_mod.clear_policy_cache()
        config.settings.agent_terminal_enabled = self._orig["enabled"]
        config.settings.doctor_query_url = self._orig["doctor_url"]
        config.settings.agent_terminal_sandbox_ro_url = self._orig["ro_url"]
        config.settings.agent_terminal_sandbox_rw_url = self._orig["rw_url"]
        config.settings.agent_terminal_sandbox_url = self._orig["sandbox_url"]
        config.settings.agent_terminal_egress_proxy_url = self._orig["proxy_url"]
        config.settings.agent_terminal_egress_proxy_secret = self._orig["proxy_secret"]
        config.settings.agent_terminal_allow_api_token = self._orig["allow_api_token"]
        config.settings.agent_terminal_doctor_admin_fallback = self._orig["admin_fallback"]
        config.settings.agent_terminal_policy_cache_ttl = self._orig["cache_ttl"]

    async def test_disabled_globally_denies_everyone(self):
        config.settings.agent_terminal_enabled = False
        pol = await policy_mod.resolve_terminal_policy(
            AuthPrincipal(kind="api_token", subject="api_token", is_admin=True)
        )
        self.assertFalse(pol.allowed)
        self.assertEqual(pol.source, "disabled")

    async def test_api_token_respects_flag(self):
        pol = await policy_mod.resolve_terminal_policy(
            AuthPrincipal(kind="api_token", subject="api_token", is_admin=True)
        )
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.workspace_mode, "rw")

        config.settings.agent_terminal_allow_api_token = False
        pol2 = await policy_mod.resolve_terminal_policy(
            AuthPrincipal(kind="api_token", subject="api_token", is_admin=True)
        )
        self.assertFalse(pol2.allowed)

    async def test_doctor_explicit_terminal_policy_and_cache(self):
        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {
            "accessible_partitions": ["agent", "monofs"],
            "terminal": {
                "enabled": True,
                "workspace": "ro",
                "network": "packages",
                "idle_timeout_minutes": 15,
                "max_sessions": 1,
            },
        }
        get_mock = AsyncMock(return_value=mock_resp)
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = get_mock

        principal = AuthPrincipal(
            kind="oidc_user",
            subject="alice@strata.io",
            is_admin=False,
            bearer_token="oidc-tok-1",
        )
        with patch.object(policy_mod.httpx, "AsyncClient", return_value=mock_client):
            pol = await policy_mod.resolve_terminal_policy(principal)
            pol_cached = await policy_mod.resolve_terminal_policy(principal)

        self.assertTrue(pol.allowed)
        self.assertEqual(pol.workspace_mode, "ro")
        self.assertEqual(pol.network_mode, "packages")
        self.assertEqual(pol.idle_timeout_seconds, 900)
        self.assertEqual(pol.max_sessions, 1)
        self.assertEqual(pol.accessible_partitions, ["agent", "monofs"])
        self.assertEqual(pol_cached, pol)
        self.assertEqual(get_mock.await_count, 1)
        self.assertEqual(
            policy_mod.resolve_sandbox_endpoint(pol.workspace_mode),
            "http://sandbox-ro:8098",
        )

    async def test_doctor_permissions_and_fail_closed(self):
        principal = AuthPrincipal(
            kind="oidc_user",
            subject="bob@strata.io",
            is_admin=False,
            bearer_token="oidc-tok-2",
        )

        mock_resp = MagicMock()
        mock_resp.status_code = 200
        mock_resp.json.return_value = {"permissions": ["terminal:rw"]}
        mock_client = MagicMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=False)
        mock_client.get = AsyncMock(return_value=mock_resp)

        with patch.object(policy_mod.httpx, "AsyncClient", return_value=mock_client):
            pol = await policy_mod.resolve_terminal_policy(principal)
        self.assertTrue(pol.allowed)
        self.assertEqual(pol.workspace_mode, "rw")
        self.assertEqual(
            policy_mod.resolve_sandbox_endpoint(pol.workspace_mode),
            "http://sandbox-rw:8099",
        )

        policy_mod.clear_policy_cache()
        mock_client.get = AsyncMock(side_effect=httpx.ConnectError("connection refused"))
        with patch.object(policy_mod.httpx, "AsyncClient", return_value=mock_client):
            denied = await policy_mod.resolve_terminal_policy(principal)
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.source, "error")

    async def test_doctor_real_ui_config_shapes(self):
        # 1. Unrestricted admin: Doctor omits accessible_partitions
        admin_pol = policy_mod._parse_doctor_ui_config(
            {
                "default_tenant": "default",
                "guardian_url": "http://guardian",
                "default_partition": "doctor",
            },
            subject="admin@example.com",
        )
        self.assertTrue(admin_pol.allowed)
        self.assertEqual(admin_pol.workspace_mode, "rw")
        self.assertEqual(admin_pol.source, "doctor_policy")

        # 2. Partition-restricted user: Doctor returns non-empty accessible_partitions
        restricted_pol = policy_mod._parse_doctor_ui_config(
            {
                "default_tenant": "default",
                "default_partition": "div-a",
                "accessible_partitions": ["div-a"],
            },
            subject="user@example.com",
        )
        self.assertTrue(restricted_pol.allowed)
        self.assertEqual(restricted_pol.workspace_mode, "ro")
        self.assertEqual(restricted_pol.network_mode, "none")
        self.assertEqual(restricted_pol.accessible_partitions, ["div-a"])

        # 3. Restricted user with empty accessible_partitions -> denied
        empty_parts_pol = policy_mod._parse_doctor_ui_config(
            {
                "default_tenant": "default",
                "default_partition": "",
                "accessible_partitions": [],
            },
            subject="nobody@example.com",
        )
        self.assertFalse(empty_parts_pol.allowed)

        # 4. Empty payload -> fail closed
        empty_pol = policy_mod._parse_doctor_ui_config({}, subject="unknown@example.com")
        self.assertFalse(empty_pol.allowed)

    def test_egress_proxy_env_minting(self):
        offline = policy_mod.TerminalPolicy(
            allowed=True,
            workspace_mode="ro",
            network_mode="none",
            subject="alice@strata.io",
        )
        self.assertEqual(policy_mod.mint_egress_proxy_env(offline, "s1"), {})

        pkgs = policy_mod.TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode="packages",
            subject="alice@strata.io",
            idle_timeout_seconds=600,
        )
        env = policy_mod.mint_egress_proxy_env(pkgs, "s1")
        self.assertIn("HTTP_PROXY", env)
        parsed = urlsplit(env["HTTP_PROXY"])
        self.assertEqual(parsed.username, "sess")
        self.assertIn(".", parsed.password or "")
        self.assertIn(".cluster.local", env["NO_PROXY"])


class SandboxServiceTests(unittest.TestCase):
    def setUp(self):
        self.tmp_ws = tempfile.TemporaryDirectory()
        self.tmp_home = tempfile.TemporaryDirectory()
        self.env_patch = patch.dict(
            os.environ,
            {
                "SANDBOX_AUTH_REQUIRED": "true",
                "SANDBOX_AUTH_TOKEN": "super-secret-sandbox-token",
                "SANDBOX_WORKSPACE_DIR": self.tmp_ws.name,
                "SANDBOX_WORKSPACE_MODE": "ro",
                "SANDBOX_HOME_ROOT": self.tmp_home.name,
                "SANDBOX_MAX_SESSIONS": "4",
                "SANDBOX_SHELL": "/bin/bash",
            },
            clear=False,
        )
        self.env_patch.start()
        self.sandbox_mod = _load_sandbox_module()
        self.client = TestClient(self.sandbox_mod.app)

    def tearDown(self):
        self.client.close()
        self.env_patch.stop()
        self.tmp_ws.cleanup()
        self.tmp_home.cleanup()

    def test_healthz_and_auth_enforcement(self):
        health = self.client.get("/healthz")
        self.assertEqual(health.status_code, 200)
        body = health.json()
        self.assertEqual(body["status"], "ok")
        self.assertEqual(body["workspace_mode"], "ro")
        self.assertTrue(body["workspace_ready"])

        unauth = self.client.post("/exec", json={"command": "pwd"})
        self.assertEqual(unauth.status_code, 401)

        with self.assertRaises(WebSocketDisconnect) as ctx:
            with self.client.websocket_connect("/ws/pty/test-unauth"):
                pass
        self.assertEqual(ctx.exception.code, 4401)

    def test_exec_strips_secrets_and_clamps_cwd(self):
        resp = self.client.post(
            "/exec",
            headers={"Authorization": "Bearer super-secret-sandbox-token"},
            json={
                "command": "pwd && printenv SANDBOX_AUTH_TOKEN || echo NO_TOKEN",
                "session_id": "s-exec-1",
                "cwd": "/etc",
            },
        )
        self.assertEqual(resp.status_code, 200)
        data = resp.json()
        self.assertEqual(data["exit_code"], 0)
        self.assertEqual(Path(data["cwd"]).resolve(), Path(self.tmp_ws.name).resolve())
        self.assertNotIn("super-secret-sandbox-token", data["output"])
        self.assertIn("NO_TOKEN", data["output"])

    def test_ws_pty_runs_without_leaking_token(self):
        headers = {"Authorization": "Bearer super-secret-sandbox-token"}
        with self.client.websocket_connect("/ws/pty/s-pty-1", headers=headers) as ws:
            ws.send_json({"type": "open", "cwd": "/etc", "cols": 80, "rows": 24})
            ready = ws.receive_json()
            self.assertEqual(ready["type"], "ready")
            self.assertEqual(ready["workspace_mode"], "ro")
            self.assertEqual(Path(ready["cwd"]).resolve(), Path(self.tmp_ws.name).resolve())

            ws.send_json(
                {
                    "type": "input",
                    "data": "echo SANDBOX_OK; printenv SANDBOX_AUTH_TOKEN; exit\n",
                }
            )
            collected = ""
            for _ in range(40):
                msg = ws.receive_json()
                if msg["type"] == "output":
                    collected += msg["data"]
                elif msg["type"] == "exit":
                    break
            self.assertIn("SANDBOX_OK", collected)
            self.assertNotIn("super-secret-sandbox-token", collected)


class TerminalManagerAndPolicyIntegrationTests(unittest.TestCase):
    def setUp(self):
        policy_mod.clear_policy_cache()
        self._orig = {
            "enabled": config.settings.agent_terminal_enabled,
            "require_sandbox": config.settings.agent_terminal_require_sandbox,
            "ro_url": config.settings.agent_terminal_sandbox_ro_url,
            "rw_url": config.settings.agent_terminal_sandbox_rw_url,
            "sandbox_url": config.settings.agent_terminal_sandbox_url,
            "auth_required": config.settings.agent_auth_required,
            "api_token": config.settings.agent_api_token,
        }
        config.settings.agent_terminal_enabled = True
        config.settings.agent_terminal_require_sandbox = True
        config.settings.agent_terminal_sandbox_ro_url = ""
        config.settings.agent_terminal_sandbox_rw_url = ""
        config.settings.agent_terminal_sandbox_url = ""
        config.settings.agent_auth_required = True
        config.settings.agent_api_token = "test-secret-token"

        app = FastAPI()
        app.include_router(chat_api.router)
        app.include_router(agent_api.router)
        self.client = TestClient(app)

    def tearDown(self):
        self.client.close()
        policy_mod.clear_policy_cache()
        config.settings.agent_terminal_enabled = self._orig["enabled"]
        config.settings.agent_terminal_require_sandbox = self._orig["require_sandbox"]
        config.settings.agent_terminal_sandbox_ro_url = self._orig["ro_url"]
        config.settings.agent_terminal_sandbox_rw_url = self._orig["rw_url"]
        config.settings.agent_terminal_sandbox_url = self._orig["sandbox_url"]
        config.settings.agent_auth_required = self._orig["auth_required"]
        config.settings.agent_api_token = self._orig["api_token"]

    def test_require_sandbox_blocks_local_shell_when_unconfigured(self):
        with patch.object(chat_api, "ensure_session", new=AsyncMock(return_value="s1")):
            with self.client.websocket_connect("/ws/chat?token=test-secret-token") as ws:
                ws.send_json({"type": "terminal_start", "session_id": "s1"})
                self.assertEqual(ws.receive_json(), {"type": "session", "session_id": "s1"})
                err = ws.receive_json()
                self.assertEqual(err["type"], "terminal_error")
                self.assertIn("sandbox", err["data"].lower())

                ws.send_json({"type": "exec", "data": "id", "session_id": "s1"})
                self.assertEqual(ws.receive_json(), {"type": "session", "session_id": "s1"})
                out = ws.receive_json()
                done = ws.receive_json()
                self.assertEqual(out["type"], "exec_output")
                self.assertIn("sandbox", out["data"].lower())
                self.assertEqual(done, {"type": "exec_done", "exit_code": 1})

    def test_ws_blocks_user_when_doctor_policy_denies(self):
        denied_policy = policy_mod.TerminalPolicy(
            allowed=False,
            workspace_mode="none",
            network_mode="none",
            subject="viewer@strata.io",
            source="doctor_policy",
            reason="Terminal access not granted by Doctor access policy",
        )
        with patch.object(
            chat_api, "resolve_terminal_policy", new=AsyncMock(return_value=denied_policy)
        ), patch.object(chat_api, "ensure_session", new=AsyncMock(return_value="s1")) as mock_ensure:
            with self.client.websocket_connect("/ws/chat?token=test-secret-token") as ws:
                ws.send_json({"type": "terminal_start", "session_id": "s1"})
                msg = ws.receive_json()
                self.assertEqual(msg["type"], "terminal_error")
                self.assertIn("Doctor", msg["data"])
            mock_ensure.assert_not_called()

    def test_agent_status_exposes_terminal_policy(self):
        config.settings.agent_terminal_sandbox_ro_url = "http://sandbox-ro:8098"
        with patch.object(agent_api, "is_opencode_available", new=AsyncMock(return_value=False)), patch.object(
            agent_api, "list_personas", return_value=[]
        ):
            resp = self.client.get(
                "/api/agent/status",
                headers={"Authorization": "Bearer test-secret-token"},
            )
        self.assertEqual(resp.status_code, 200)
        terminal = resp.json()["terminal"]
        self.assertTrue(terminal["enabled"])
        self.assertTrue(terminal["allowed"])
        self.assertTrue(terminal["sandbox_configured"])
        self.assertTrue(terminal["sandboxed"])


class TerminalManagerRoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._orig = {
            "require_sandbox": config.settings.agent_terminal_require_sandbox,
            "ro_url": config.settings.agent_terminal_sandbox_ro_url,
            "rw_url": config.settings.agent_terminal_sandbox_rw_url,
        }
        config.settings.agent_terminal_require_sandbox = True
        config.settings.agent_terminal_sandbox_ro_url = "http://sandbox-ro:8098"
        config.settings.agent_terminal_sandbox_rw_url = "http://sandbox-rw:8099"

    def tearDown(self):
        config.settings.agent_terminal_require_sandbox = self._orig["require_sandbox"]
        config.settings.agent_terminal_sandbox_ro_url = self._orig["ro_url"]
        config.settings.agent_terminal_sandbox_rw_url = self._orig["rw_url"]

    async def test_routes_ro_vs_rw_and_enforces_max_sessions(self):
        mgr = exec_mod.TerminalManager()
        ro_pol = policy_mod.TerminalPolicy(
            allowed=True,
            workspace_mode="ro",
            network_mode="none",
            max_sessions=1,
            subject="alice@strata.io",
            source="doctor_policy",
        )
        rw_pol = policy_mod.TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode="packages",
            max_sessions=2,
            subject="bob@strata.io",
            source="doctor_policy",
        )

        with patch.object(
            exec_mod.session_mgr, "get_terminal_state", new=AsyncMock(return_value=None)
        ), patch.object(
            exec_mod.RemoteSandboxSession, "connect", new=AsyncMock()
        ):
            s_ro = await mgr.ensure_session("sess-ro-1", policy=ro_pol)
            s_rw = await mgr.ensure_session("sess-rw-1", policy=rw_pol)
            self.assertEqual(s_ro.endpoint, "http://sandbox-ro:8098")
            self.assertEqual(s_rw.endpoint, "http://sandbox-rw:8099")

            with self.assertRaises(RuntimeError) as ctx:
                await mgr.ensure_session("sess-ro-2", policy=ro_pol)
            self.assertIn("Maximum concurrent terminal sessions", str(ctx.exception))

            await mgr.stop()

    async def test_scrollback_replay_on_subscribe_and_reattach(self):
        mgr = exec_mod.TerminalManager()
        pol = policy_mod.TerminalPolicy(
            allowed=True,
            workspace_mode="rw",
            network_mode="none",
            max_sessions=2,
            subject="alice@strata.io",
            source="doctor_policy",
        )

        async def fake_connect(remote_self):
            remote_self._append_scrollback("sandbox:/workspace$ ")

        with patch.object(
            exec_mod.session_mgr, "get_terminal_state", new=AsyncMock(return_value=None)
        ), patch.object(
            exec_mod.session_mgr, "list_terminal_history", new=AsyncMock(return_value=[])
        ), patch.object(
            exec_mod.RemoteSandboxSession, "connect", new=fake_connect
        ):
            q1 = await mgr.subscribe("sess-replay-1", policy=pol)
            msgs1 = []
            while not q1.empty():
                msgs1.append(q1.get_nowait())
            self.assertIn("terminal_ready", [m["type"] for m in msgs1])
            self.assertTrue(
                any(m["type"] == "terminal_output" and "sandbox:/workspace$" in m["data"] for m in msgs1)
            )
            await mgr.unsubscribe("sess-replay-1", q1)

            q2 = await mgr.subscribe("sess-replay-1", policy=pol)
            msgs2 = []
            while not q2.empty():
                msgs2.append(q2.get_nowait())
            self.assertTrue(
                any(m["type"] == "terminal_output" and "sandbox:/workspace$" in m["data"] for m in msgs2)
            )
            await mgr.stop()


class K8sAndDockerHardeningTests(unittest.TestCase):
    def test_sandbox_dockerfile_has_no_sudo_or_fuse(self):
        dockerfile = (REPO_ROOT / "sandbox" / "Dockerfile").read_text()
        self.assertNotIn("sudo", dockerfile)
        self.assertNotIn("fuse3", dockerfile)
        self.assertIn("USER 10001:10001", dockerfile)

    def test_k8s_base_and_overlays_enforce_isolation(self):
        base_dir = REPO_ROOT / "deploy" / "k8s" / "sandbox" / "base"
        sa = yaml.safe_load((base_dir / "serviceaccount.yaml").read_text())
        self.assertFalse(sa["automountServiceAccountToken"])

        dep = yaml.safe_load((base_dir / "deployment.yaml").read_text())
        pod_spec = dep["spec"]["template"]["spec"]
        self.assertFalse(pod_spec["automountServiceAccountToken"])
        self.assertFalse(pod_spec["shareProcessNamespace"])

        containers = {c["name"]: c for c in pod_spec["containers"]}
        for name in ("sandbox-ro", "sandbox-rw"):
            sc = containers[name]["securityContext"]
            self.assertTrue(sc["runAsNonRoot"])
            self.assertFalse(sc["allowPrivilegeEscalation"])
            self.assertTrue(sc["readOnlyRootFilesystem"])
            self.assertEqual(sc["capabilities"]["drop"], ["ALL"])

        ro_mounts = {m["mountPath"]: m for m in containers["sandbox-ro"]["volumeMounts"]}
        rw_mounts = {m["mountPath"]: m for m in containers["sandbox-rw"]["volumeMounts"]}
        self.assertTrue(ro_mounts["/workspace"]["readOnly"])
        self.assertFalse(rw_mounts["/workspace"]["readOnly"])

        netpol = yaml.safe_load((base_dir / "networkpolicy.yaml").read_text())
        self.assertEqual(netpol["spec"]["policyTypes"], ["Ingress", "Egress"])

        overlays_dir = REPO_ROOT / "deploy" / "k8s" / "sandbox" / "overlays"
        fuse_patch = yaml.safe_load(
            (overlays_dir / "fuse-sidecar" / "patch-monofs-mounter.yaml").read_text()
        )
        fuse_containers = {
            c["name"]: c for c in fuse_patch["spec"]["template"]["spec"]["containers"]
        }
        self.assertTrue(fuse_containers["monofs-mounter"]["securityContext"]["privileged"])
        mounter_mounts = {
            m["mountPath"]: m for m in fuse_containers["monofs-mounter"]["volumeMounts"]
        }
        self.assertEqual(mounter_mounts["/workspace"]["mountPropagation"], "Bidirectional")
        for shell_name in ("sandbox-ro", "sandbox-rw"):
            mounts = {m["mountPath"]: m for m in fuse_containers[shell_name]["volumeMounts"]}
            self.assertEqual(mounts["/workspace"]["mountPropagation"], "HostToContainer")
            self.assertNotIn("/data/monofs-overlay", mounts)

        for restricted_overlay in ("restricted-csi", "restricted-headless"):
            for yaml_file in (overlays_dir / restricted_overlay).glob("*.yaml"):
                doc = yaml.safe_load(yaml_file.read_text())
                text_dump = yaml.safe_dump(doc)
                self.assertNotIn("privileged: true", text_dump)

    def test_backend_external_llm_egress_policy_and_compose_nets(self):
        base_dir = REPO_ROOT / "deploy" / "k8s" / "sandbox" / "base"
        kustom = yaml.safe_load((base_dir / "kustomization.yaml").read_text())
        self.assertIn("backend-networkpolicy.yaml", kustom["resources"])

        bnp = yaml.safe_load((base_dir / "backend-networkpolicy.yaml").read_text())
        self.assertEqual(bnp["spec"]["podSelector"]["matchLabels"], {"app": "lagent-backend"})
        egress_rules = bnp["spec"]["egress"]
        https_rules = [
            rule
            for rule in egress_rules
            if any(p.get("port") == 443 and p.get("protocol") == "TCP" for p in rule.get("ports", []))
        ]
        self.assertTrue(https_rules)
        ip_blocks = [
            peer["ipBlock"]
            for rule in https_rules
            for peer in rule.get("to", [])
            if "ipBlock" in peer
        ]
        self.assertTrue(any("169.254.169.254/32" in blk.get("except", []) for blk in ip_blocks))

        sandbox_egress_ports = [
            p.get("port")
            for rule in egress_rules
            for p in rule.get("ports", [])
            if any(
                peer.get("podSelector", {}).get("matchLabels") == {"app": "lagent-sandbox"}
                for peer in rule.get("to", [])
            )
        ]
        self.assertIn(8098, sandbox_egress_ports)
        self.assertIn(8099, sandbox_egress_ports)

        compose = yaml.safe_load((REPO_ROOT / "docker-compose.yml").read_text())
        services = compose["services"]
        self.assertEqual(set(services["backend"]["networks"]), {"lagent-net", "sandbox-net"})
        self.assertEqual(services["sandbox-ro"]["networks"], ["sandbox-net"])
        self.assertEqual(services["sandbox-rw"]["networks"], ["sandbox-net"])
        self.assertTrue(compose["networks"]["sandbox-net"]["internal"])


if __name__ == "__main__":
    unittest.main()
