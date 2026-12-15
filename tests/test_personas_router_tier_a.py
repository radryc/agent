import sys
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.agent import personas  # noqa: E402
from app.agent import router  # noqa: E402


class PersonaEdgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    def test_unknown_persona_falls_back_to_default(self):
        self.assertIsNone(personas.get_persona("unknown"))
        self.assertFalse(personas.is_persona_id("unknown"))
        self.assertIsNone(personas.allowed_tools("unknown"))
        config._runtime_overrides.pop("assistant_system_prompt", None)
        self.assertEqual(
            personas.persona_system_prompt("unknown"),
            personas.ASSISTANT_DEFAULT_PROMPT,
        )

    def test_local_engine_variants(self):
        config._runtime_overrides.update({"llm_mode": "external", "llm_fallback_base_url": "https://api.example.com", "llm_fallback_api_key": "k", "llm_fallback_provider": ""})
        engine = personas._local_engine()
        self.assertEqual(engine.id, "local")
        self.assertTrue(engine.available)
        self.assertIn("External-only", engine.detail)

        config._runtime_overrides.update({"llm_mode": "hybrid", "llm_fallback_base_url": "https://api.example.com", "llm_fallback_api_key": "k"})
        engine2 = personas._local_engine()
        self.assertIn("hybrid", engine2.detail)

        with patch.object(
            personas, "profile_config", side_effect=ValueError("bad")
        ):
            engine3 = personas._local_engine()
        self.assertIn("misconfigured", engine3.label)

    def test_deepseek_engine_key_missing(self):
        config._runtime_overrides.update(
            {"steve_llm_base_url": "https://api.example.com", "steve_llm_api_key": ""}
        )
        engine = personas._deepseek_engine()
        self.assertFalse(engine.available)
        self.assertIn("no API key", engine.detail)

    async def test_opencode_engine_paths(self):
        config._runtime_overrides["opencode_server_url"] = ""
        engine = await personas._opencode_engine()
        self.assertFalse(engine.available)
        self.assertIn("no OpenCode", engine.detail)

        config._runtime_overrides["opencode_server_url"] = "http://oc:1234"
        with patch(
            "app.agent.opencode.is_opencode_available", AsyncMock(return_value=True)
        ):
            engine2 = await personas._opencode_engine()
        self.assertTrue(engine2.available)
        self.assertIn("OpenCode server at", engine2.detail)

        with patch(
            "app.agent.opencode.is_opencode_available",
            AsyncMock(side_effect=RuntimeError("boom")),
        ):
            engine3 = await personas._opencode_engine()
        self.assertFalse(engine3.available)

    async def test_resolve_engine_variants(self):
        config._runtime_overrides["steve_engine"] = ""
        otto = await personas.resolve_engine("otto")
        self.assertEqual(otto.id, "local")

        config._runtime_overrides["steve_engine"] = "auto"
        config._runtime_overrides["steve_llm_base_url"] = ""
        local = await personas.resolve_engine("steve")
        self.assertEqual(local.id, "local")

        config._runtime_overrides.update(
            {"steve_engine": "deepseek", "steve_llm_base_url": "https://d", "steve_llm_api_key": "k"}
        )
        deep = await personas.resolve_engine("steve")
        self.assertEqual(deep.id, "deepseek")

        config._runtime_overrides["steve_engine"] = "local"
        self.assertEqual((await personas.resolve_engine("steve")).id, "local")

        config._runtime_overrides.update(
            {
                "steve_engine": "gemini",
                "llm_providers_json": '{"gemini": {"base_url": "https://g", "api_key": "k"}}',
            }
        )
        provider = await personas.resolve_engine("steve")
        self.assertEqual(provider.id, "provider:gemini")
        self.assertIn("Named provider", provider.detail)

        config._runtime_overrides["steve_engine"] = "opencode"
        with patch.object(
            personas,
            "_opencode_engine",
            AsyncMock(return_value=personas.EngineStatus("opencode", "OpenCode", True, "ok")),
        ):
            oc = await personas.resolve_engine("steve")
        self.assertEqual(oc.id, "opencode")

    def test_engine_profile(self):
        self.assertEqual(personas.engine_profile(""), "local")
        self.assertEqual(personas.engine_profile("deepseek"), "steve")
        self.assertEqual(personas.engine_profile("provider:x"), "provider:x")


class RouterEdgeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._saved = dict(config._runtime_overrides)

    def tearDown(self):
        config._runtime_overrides.clear()
        config._runtime_overrides.update(self._saved)

    def test_empty_helpers(self):
        self.assertTrue(router.looks_like_followup(""))
        self.assertTrue(router.looks_like_followup("yes please"))
        self.assertIsNone(router.keyword_route(""))
        self.assertIsNone(router.keyword_route("   "))

    async def test_classify_persona(self):
        self.assertIsNone(await router.classify_persona(""))
        with patch.object(
            router, "chat_completion", AsyncMock(return_value="steve")
        ):
            self.assertEqual(await router.classify_persona("write code"), "steve")
        with patch.object(
            router, "chat_completion", AsyncMock(return_value="unclear")
        ):
            self.assertIsNone(await router.classify_persona("hello"))
        with patch.object(
            router, "chat_completion", AsyncMock(side_effect=RuntimeError("boom"))
        ):
            self.assertIsNone(await router.classify_persona("hello"))

    async def test_resolve_classifier_paths(self):
        config._runtime_overrides["auto_switch_enabled"] = True
        # When default_persona is otto, first turn without keywords invokes classifier.
        config._runtime_overrides["default_persona"] = "otto"
        with patch.object(
            router, "classify_persona", AsyncMock(return_value="steve")
        ):
            persona, reason = await router.resolve_persona(
                requested="auto", active_persona=None, message="hello there"
            )
        self.assertEqual((persona, reason), ("steve", "classifier"))
        config._runtime_overrides.pop("default_persona", None)

        with patch.object(
            router, "classify_persona", AsyncMock(return_value="otto")
        ):
            persona, reason = await router.resolve_persona(
                requested="auto",
                active_persona="steve",
                message="describe the general situation from earlier today please",
            )
        self.assertEqual((persona, reason), ("otto", "classifier"))

        with patch.object(
            router, "classify_persona", AsyncMock(return_value="steve")
        ):
            persona, reason = await router.resolve_persona(
                requested="auto",
                active_persona="steve",
                message="describe the general situation from earlier today please",
            )
        self.assertEqual((persona, reason), ("steve", "sticky"))

        with patch.object(
            router, "classify_persona", AsyncMock(return_value=None)
        ):
            persona, reason = await router.resolve_persona(
                requested="auto", active_persona=None, message="hello there"
            )
        self.assertEqual((persona, reason), ("assistant", "default"))

        with patch.object(
            router, "classify_persona", AsyncMock(return_value=None)
        ):
            persona, reason = await router.resolve_persona(
                requested="auto", active_persona="otto", message="describe the general situation from earlier today please"
            )
        self.assertEqual((persona, reason), ("otto", "sticky"))


if __name__ == "__main__":
    unittest.main()
