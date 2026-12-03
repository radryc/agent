"""Tier A coverage for app.agent.opencode (SDK bridge, fully mocked)."""

import sys
import types
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.agent import opencode  # noqa: E402


class StubProcessError(Exception):
    pass


class FakeResponse:
    def __init__(self, status_code=200, text="ok", json_data=None):
        self.status_code = status_code
        self.text = text
        self._json = json_data
        self.headers = {}

    def json(self):
        return self._json

    def raise_for_status(self):
        if self.status_code >= 400:
            import httpx

            request = httpx.Request("GET", "http://test")
            raise httpx.HTTPStatusError(
                "boom", request=request, response=httpx.Response(self.status_code, request=request)
            )


class FakeClient:
    def __init__(self, responses=None, exc=None):
        self.responses = list(responses or [])
        self.exc = exc
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def get(self, url):
        self.calls.append(url)
        if self.exc:
            raise self.exc
        if not self.responses:
            return FakeResponse(200)
        return self.responses.pop(0)


def _runtime(mapping):
    def _get(key):
        return mapping.get(key)
    return _get


def _sdk_module(behaviour):
    module = types.ModuleType("opencode_agent_sdk")

    class AgentOptions:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

    class TextBlock:
        def __init__(self, text):
            self.text = text

    class AssistantMessage:
        def __init__(self, content):
            self.content = content

    class ResultMessage:
        def __init__(self, session_id=None, is_error=False):
            self.session_id = session_id
            self.is_error = is_error

    class SDKClient:
        def __init__(self, options):
            self.options = options
            behaviour["client"] = self
            self.connected = False
            self.queried = None
            self.disconnected = False

        async def connect(self):
            self.connected = True
            if behaviour.get("connect_exc"):
                raise behaviour["connect_exc"]

        async def query(self, prompt):
            self.queried = prompt

        async def receive_response(self):
            for item in behaviour.get("messages", []):
                if isinstance(item, Exception):
                    raise item
                yield item

        async def disconnect(self):
            self.disconnected = True
            if behaviour.get("disconnect_exc"):
                raise behaviour["disconnect_exc"]

    module.AgentOptions = AgentOptions
    module.TextBlock = TextBlock
    module.AssistantMessage = AssistantMessage
    module.ResultMessage = ResultMessage
    module.SDKClient = SDKClient

    errors = types.ModuleType("opencode_agent_sdk._errors")

    errors.ProcessError = StubProcessError
    module._errors = errors
    return module, errors


SDK_PATCH = None


def _patch_sdk(behaviour):
    module, errors = _sdk_module(behaviour)
    return patch.dict(
        sys.modules,
        {"opencode_agent_sdk": module, "opencode_agent_sdk._errors": errors},
    )


class AvailabilityTest(unittest.IsolatedAsyncioTestCase):
    async def test_server_url_and_sdk_import_helpers(self):
        with patch.object(opencode, "get_runtime", return_value="  http://oc  "):
            self.assertEqual(opencode._server_url(), "http://oc")
        module, _errors = _sdk_module({})
        with patch.dict(sys.modules, {"opencode_agent_sdk": module}):
            self.assertTrue(opencode._sdk_import_ok())

    async def test_sdk_import_helper_false(self):
        with patch.dict(sys.modules, {"opencode_agent_sdk": None}):
            self.assertFalse(opencode._sdk_import_ok())

    async def test_no_server_url(self):
        with patch.object(opencode, "_server_url", return_value=""):
            self.assertFalse(await opencode.is_opencode_available())

    async def test_sdk_missing(self):
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode, "_sdk_import_ok", return_value=False
        ):
            self.assertFalse(await opencode.is_opencode_available())

    async def test_probe_success(self):
        client = FakeClient([FakeResponse(404), FakeResponse(200)])
        with patch.object(opencode, "_server_url", return_value="http://oc/"), patch.object(
            opencode, "_sdk_import_ok", return_value=True
        ), patch.object(opencode.httpx, "AsyncClient", return_value=client):
            self.assertTrue(await opencode.is_opencode_available())
        self.assertEqual(client.calls, ["http://oc/health"])

    async def test_probe_all_5xx(self):
        client = FakeClient([FakeResponse(500), FakeResponse(503), FakeResponse(500)])
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode, "_sdk_import_ok", return_value=True
        ), patch.object(opencode.httpx, "AsyncClient", return_value=client):
            self.assertFalse(await opencode.is_opencode_available())

    async def test_probe_exception(self):
        client = FakeClient(exc=RuntimeError("down"))
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode, "_sdk_import_ok", return_value=True
        ), patch.object(opencode.httpx, "AsyncClient", return_value=client):
            self.assertFalse(await opencode.is_opencode_available())


class StreamTest(unittest.IsolatedAsyncioTestCase):
    async def _collect(self, behaviour, **kwargs):
        with _patch_sdk(behaviour), patch.object(
            opencode, "_server_url", return_value="http://oc"
        ), patch.object(opencode, "_sdk_import_ok", return_value=True), patch.object(
            opencode, "get_runtime", side_effect=_runtime({})
        ):
            chunks = []
            async for chunk in opencode.OpenCodeAgentService().stream(
                "prompt", **kwargs
            ):
                chunks.append(chunk)
            return chunks

    async def test_missing_server_config(self):
        with patch.object(opencode, "_server_url", return_value=""):
            service = opencode.OpenCodeAgentService()
            chunks = [chunk async for chunk in service.stream("hi")]
        self.assertTrue(any("not configured" in c for c in chunks))

    async def test_missing_sdk(self):
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode, "_sdk_import_ok", return_value=False
        ):
            service = opencode.OpenCodeAgentService()
            chunks = [chunk async for chunk in service.stream("hi")]
        self.assertTrue(any("SDK is not installed" in c for c in chunks))

    async def test_stream_success_and_resume(self):
        module, _ = _sdk_module({})
        behaviour = {"messages": []}
        with _patch_sdk(behaviour) as _patched:
            sdk = sys.modules["opencode_agent_sdk"]
            sdk = sdk
            TextBlock = sdk.TextBlock
            AssistantMessage = sdk.AssistantMessage
            ResultMessage = sdk.ResultMessage
            behaviour["messages"] = [
                AssistantMessage([TextBlock("hello "), TextBlock(""), "raw"]),
                ResultMessage(session_id="sess-42"),
                ResultMessage(is_error=True),
                AssistantMessage([TextBlock("bye")]),
            ]
            with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
                opencode,
                "_sdk_import_ok",
                return_value=True,
            ), patch.object(
                opencode,
                "get_runtime",
                side_effect=_runtime(
                    {
                        "opencode_model": "m",
                        "opencode_provider_id": "p",
                        "opencode_system_prompt": "sp",
                    }
                ),
            ):
                service = opencode.OpenCodeAgentService()
                chunks = [c async for c in service.stream("hi", session_id="s1", cwd="/tmp")]
                chunks2 = [c async for c in service.stream("again", session_id="s1", cwd="/tmp")]
        self.assertIn("hello ", chunks)
        self.assertIn("bye", chunks)
        self.assertTrue(any("error result" in c for c in chunks))
        self.assertEqual(service._resume_by_session["s1"], "sess-42")
        # Second stream shows the resumed id reached AgentOptions.
        self.assertEqual(behaviour["client"].options.kwargs["resume"], "sess-42")
        self.assertEqual(behaviour["client"].options.kwargs["cwd"], "/tmp")
        self.assertEqual(behaviour["client"].options.kwargs["model"], "m")
        self.assertEqual(behaviour["client"].options.kwargs["system_prompt"], "sp")

    async def test_stream_default_cwd_uses_fuse_mount(self):
        behaviour = {"messages": []}
        with _patch_sdk(behaviour):
            with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
                opencode, "_sdk_import_ok", return_value=True
            ), patch.object(opencode, "get_runtime", side_effect=_runtime({})), patch(
                "app.agent.workspace.fuse_mount_active", return_value=True
            ), patch(
                "app.agent.workspace.mount_root", return_value=Path("/workspace")
            ):
                service = opencode.OpenCodeAgentService()
                _ = [c async for c in service.stream("hi")]
        self.assertEqual(behaviour["client"].options.kwargs["cwd"], "/workspace")

    async def test_stream_default_cwd_falls_back_to_cwd(self):
        behaviour = {"messages": []}
        with _patch_sdk(behaviour):
            with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
                opencode, "_sdk_import_ok", return_value=True
            ), patch.object(opencode, "get_runtime", side_effect=_runtime({})), patch(
                "app.agent.workspace.fuse_mount_active", return_value=False
            ), patch("os.getcwd", return_value="/cwd"):
                service = opencode.OpenCodeAgentService()
                _ = [c async for c in service.stream("hi")]
        self.assertEqual(behaviour["client"].options.kwargs["cwd"], "/cwd")

    async def test_stream_process_error(self):
        behaviour = {"connect_exc": StubProcessError("bad process")}
        chunks = await self._collect(behaviour, cwd="/tmp")
        self.assertTrue(any("request failed: bad process" in c for c in chunks))

    async def test_stream_generic_error(self):
        behaviour = {"connect_exc": ValueError("kaboom")}
        chunks = await self._collect(behaviour, cwd="/tmp")
        self.assertTrue(any("request failed: kaboom" in c for c in chunks))

    async def test_disconnect_error_is_swallowed(self):
        module, errors = _sdk_module({"disconnect_exc": RuntimeError("ignore")})
        behaviour = {"disconnect_exc": RuntimeError("ignore")}
        chunks = await self._collect(behaviour, cwd="/tmp")
        self.assertEqual(chunks, [])


class CatalogTest(unittest.IsolatedAsyncioTestCase):
    async def test_models_dict_and_list(self):
        client = FakeClient(
            [
                FakeResponse(
                    200,
                    json_data={
                        "models": [
                            {"provider_id": "p", "model_id": "m", "display_name": "M"},
                            {"provider_id": "p", "id": "m2"},
                        ]
                    },
                )
            ]
        )
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode.httpx, "AsyncClient", return_value=client
        ):
            models = await opencode.list_opencode_models()
        self.assertEqual(len(models), 2)
        self.assertEqual(models[1]["model_id"], "m2")
        self.assertEqual(models[1]["display_name"], "p/m2")

    async def test_models_non_200_and_exception(self):
        client = FakeClient([FakeResponse(500)])
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode.httpx, "AsyncClient", return_value=client
        ):
            self.assertEqual(await opencode.list_opencode_models(), [])

        client = FakeClient(exc=RuntimeError("x"))
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode.httpx, "AsyncClient", return_value=client
        ):
            self.assertEqual(await opencode.list_opencode_models(), [])

    async def test_providers(self):
        client = FakeClient(
            [
                FakeResponse(
                    200,
                    json_data={
                        "providers": [
                            {"id": "a", "name": "A"},
                            {"provider_id": "b"},
                            {"id": "c"},
                        ]
                    },
                )
            ]
        )
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode.httpx, "AsyncClient", return_value=client
        ):
            providers = await opencode.list_opencode_providers()
        self.assertEqual(providers[0], {"id": "a", "name": "A"})
        self.assertEqual(providers[1]["id"], "b")
        self.assertEqual(providers[2]["name"], "c")

    async def test_providers_error(self):
        client = FakeClient(exc=RuntimeError("x"))
        with patch.object(opencode, "_server_url", return_value="http://oc"), patch.object(
            opencode.httpx, "AsyncClient", return_value=client
        ):
            self.assertEqual(await opencode.list_opencode_providers(), [])


class RunOpencodeTest(unittest.IsolatedAsyncioTestCase):
    async def test_delegates_to_service(self):
        async def fake_stream(*_args, **_kwargs):
            yield "a"
            yield "b"

        with patch.object(
            opencode._opencode_service, "stream", side_effect=fake_stream
        ) as stream:
            chunks = [c async for c in opencode.run_opencode("p", session_id="s")]
        self.assertEqual(chunks, ["a", "b"])
        stream.assert_called_once()


if __name__ == "__main__":
    unittest.main()
