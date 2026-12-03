from __future__ import annotations

import base64
import json
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi import HTTPException

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

from app.auth import api_auth  # noqa: E402
from app.config import settings  # noqa: E402


def _request(authorization: str | None = None):
    headers = {} if authorization is None else {"authorization": authorization}
    return SimpleNamespace(headers=headers)


def _claims(**payload) -> str:
    body = base64.urlsafe_b64encode(json.dumps(payload).encode()).decode().rstrip("=")
    return f"header.{body}.sig"


class TokenHelpersTest(unittest.TestCase):
    def test_extract_bearer_token(self):
        self.assertEqual(api_auth._extract_bearer_token(None), "")
        self.assertEqual(api_auth._extract_bearer_token("Basic abc"), "")
        self.assertEqual(api_auth._extract_bearer_token("Bearer  tok  "), "tok")

    def test_matches_api_token(self):
        original = settings.agent_api_token
        try:
            settings.agent_api_token = ""
            self.assertFalse(api_auth._matches_api_token("x"))
            settings.agent_api_token = "secret"
            self.assertFalse(api_auth._matches_api_token(None))
            self.assertFalse(api_auth._matches_api_token("other"))
            self.assertTrue(api_auth._matches_api_token(" secret "))
        finally:
            settings.agent_api_token = original

    def test_token_claims(self):
        self.assertEqual(api_auth._token_claims(""), {})
        self.assertEqual(api_auth._token_claims("a.b"), {})
        self.assertEqual(api_auth._token_claims("a.!!!.c"), {})
        self.assertEqual(api_auth._token_claims("a." + base64.urlsafe_b64encode(b"[1]").decode() + ".c"), {})
        self.assertEqual(api_auth._token_claims(_claims(groups=["x"])), {"groups": ["x"]})

    def test_oidc_user_is_admin(self):
        with patch.object(api_auth, "get_runtime", return_value=""):
            self.assertFalse(api_auth._oidc_user_is_admin())
        with patch.object(api_auth, "get_runtime", return_value="sre, admin"), patch.object(
            api_auth.oidc,
            "_user_state",
            SimpleNamespace(access_token=_claims(groups=["Admin"])),
        ):
            self.assertTrue(api_auth._oidc_user_is_admin())
        with patch.object(api_auth, "get_runtime", return_value="sre"), patch.object(
            api_auth.oidc,
            "_user_state",
            SimpleNamespace(access_token=_claims(realm_access={"roles": ["sre"]})),
        ):
            self.assertTrue(api_auth._oidc_user_is_admin())
        with patch.object(api_auth, "get_runtime", return_value="sre"), patch.object(
            api_auth.oidc,
            "_user_state",
            SimpleNamespace(access_token=_claims(groups=["other"])),
        ):
            self.assertFalse(api_auth._oidc_user_is_admin())


class OidcSessionTest(unittest.IsolatedAsyncioTestCase):
    async def test_valid_session(self):
        with patch.object(api_auth.oidc, "_user_state", SimpleNamespace(valid=True, refresh_token="")):
            self.assertTrue(await api_auth._has_valid_oidc_session())

    async def test_refresh_session(self):
        state = SimpleNamespace(valid=False, refresh_token="refresh")

        async def refresh():
            state.valid = True

        with patch.object(api_auth.oidc, "_user_state", state), patch.object(
            api_auth.oidc, "get_token", AsyncMock(side_effect=refresh)
        ) as get_token:
            self.assertTrue(await api_auth._has_valid_oidc_session())
        get_token.assert_awaited_once()

    async def test_no_session(self):
        with patch.object(api_auth.oidc, "_user_state", SimpleNamespace(valid=False, refresh_token="")):
            self.assertFalse(await api_auth._has_valid_oidc_session())


class RequireAuthTest(unittest.IsolatedAsyncioTestCase):
    async def test_require_api_auth(self):
        original_auth, original_token = settings.agent_auth_required, settings.agent_api_token
        try:
            settings.agent_auth_required = False
            await api_auth.require_api_auth(_request())

            settings.agent_auth_required = True
            settings.agent_api_token = "secret"
            await api_auth.require_api_auth(_request("Bearer secret"))

            with patch.object(api_auth, "_has_valid_oidc_session", AsyncMock(return_value=True)):
                await api_auth.require_api_auth(_request())

            with patch.object(api_auth, "_has_valid_oidc_session", AsyncMock(return_value=False)):
                with self.assertRaises(HTTPException) as ctx:
                    await api_auth.require_api_auth(_request())
            self.assertEqual(ctx.exception.status_code, 401)
        finally:
            settings.agent_auth_required, settings.agent_api_token = original_auth, original_token

    async def test_require_admin_auth(self):
        original_auth, original_token = settings.agent_auth_required, settings.agent_api_token
        try:
            settings.agent_auth_required = True
            settings.agent_api_token = "secret"
            await api_auth.require_admin_auth(_request("Bearer secret"))

            with patch.object(api_auth, "_has_valid_oidc_session", AsyncMock(return_value=True)), patch.object(
                api_auth, "_oidc_user_is_admin", return_value=True
            ):
                await api_auth.require_admin_auth(_request())

            with patch.object(api_auth, "_has_valid_oidc_session", AsyncMock(return_value=True)), patch.object(
                api_auth, "_oidc_user_is_admin", return_value=False
            ):
                with self.assertRaises(HTTPException) as ctx:
                    await api_auth.require_admin_auth(_request())
            self.assertEqual(ctx.exception.status_code, 403)
        finally:
            settings.agent_auth_required, settings.agent_api_token = original_auth, original_token


if __name__ == "__main__":
    unittest.main()
