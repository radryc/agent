import asyncio
import base64
import json
import sys
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import ec, padding, rsa
from cryptography.hazmat.primitives.asymmetric.utils import decode_dss_signature

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT / "backend"))

import app.config as config  # noqa: E402
from app.auth import oidc as oidc_mod  # noqa: E402
from app.auth.oidc import (  # noqa: E402
    LoginFlow,
    OIDCError,
    OIDCTokenProvider,
    TokenState,
    oidc,
)


def _b64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def _int_bytes(value: int) -> bytes:
    return value.to_bytes(max(1, (value.bit_length() + 7) // 8), "big")


RSA_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
EC_KEY = ec.generate_private_key(ec.SECP256R1())


def _rsa_jwk(kid="rsa-key"):
    numbers = RSA_KEY.public_key().public_numbers()
    return {
        "kty": "RSA",
        "kid": kid,
        "n": _b64url(_int_bytes(numbers.n)),
        "e": _b64url(_int_bytes(numbers.e)),
    }


def _ec_jwk(kid="ec-key"):
    numbers = EC_KEY.public_key().public_numbers()
    return {
        "kty": "EC",
        "kid": kid,
        "crv": "P-256",
        "x": _b64url(_int_bytes(numbers.x)),
        "y": _b64url(_int_bytes(numbers.y)),
    }


def _sign_rs256(claims, kid="rsa-key"):
    header = {"alg": "RS256", "typ": "JWT", "kid": kid}
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}."
        f"{_b64url(json.dumps(claims).encode())}"
    )
    sig = RSA_KEY.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_b64url(sig)}"


def _sign_es256(claims, kid="ec-key"):
    header = {"alg": "ES256", "typ": "JWT", "kid": kid}
    signing_input = (
        f"{_b64url(json.dumps(header).encode())}."
        f"{_b64url(json.dumps(claims).encode())}"
    )
    der = EC_KEY.sign(signing_input.encode(), ec.ECDSA(hashes.SHA256()))
    r, s = decode_dss_signature(der)
    sig = r.to_bytes(32, "big") + s.to_bytes(32, "big")
    return f"{signing_input}.{_b64url(sig)}"


class FakeResponse:
    def __init__(self, status_code=200, payload=None):
        self.status_code = status_code
        self._payload = payload if payload is not None else {}
        self.text = json.dumps(self._payload)

    def json(self):
        return self._payload


def fake_client(*responses, get_responses=None):
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.__aexit__.return_value = False
    client.post = AsyncMock(side_effect=list(responses))
    if get_responses is not None:
        client.get = AsyncMock(side_effect=list(get_responses))
    return client


KEYS = (
    "agent_oidc_issuer",
    "agent_oidc_token_url",
    "agent_oidc_device_authorization_url",
    "agent_oidc_client_id",
    "agent_oidc_client_secret",
    "agent_oidc_audience",
    "agent_oidc_scope",
    "agent_oidc_token",
    "agent_oidc_public_base_url",
    "agent_oidc_authorization_url",
)


class ProviderCase(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        oidc.logout()
        oidc._jwks_cache.clear()
        for key in KEYS:
            config._runtime_overrides.pop(key, None)

    def tearDown(self):
        oidc.logout()
        for key in KEYS:
            config._runtime_overrides.pop(key, None)

    def _set(self, **values):
        config._runtime_overrides.update(values)


class HelperTest(unittest.TestCase):
    def test_publicize_url(self):
        self.assertEqual(oidc_mod._publicize_url("", "http://public"), "")
        self.assertEqual(oidc_mod._publicize_url("http://inner/x", ""), "http://inner/x")
        self.assertEqual(
            oidc_mod._publicize_url(
                "http://inner/device?code=1", "http://public:9020"
            ),
            "http://public:9020/device?code=1",
        )
        self.assertEqual(
            oidc_mod._publicize_url(
                "http://inner/application/o/device", "http://public/auth"
            ),
            "http://public/auth/application/o/device",
        )
        self.assertEqual(
            oidc_mod._publicize_url(
                "http://inner/auth/device", "http://public/auth"
            ),
            "http://public/auth/device",
        )

    def test_pkce_and_jwt_decoding(self):
        challenge = oidc_mod._pkce_challenge("verifier")
        self.assertEqual(len(challenge), 43)
        payload = _b64url(json.dumps({"a": 1}).encode())
        self.assertEqual(oidc_mod._b64url_decode_json(payload), {"a": 1})
        with self.assertRaises(ValueError):
            oidc_mod._b64url_decode_json(_b64url(b"[1]"))

        with self.assertRaises(OIDCError):
            oidc_mod._decode_jwt_parts("not-a-token")
        with self.assertRaises(OIDCError):
            oidc_mod._decode_jwt_parts("a.!!.c")
        self.assertEqual(oidc_mod._jwt_subject("bad"), "")
        token = _sign_rs256({"email": "a@b.c"})
        self.assertEqual(oidc_mod._jwt_subject(token), "a@b.c")

    def test_jwk_public_key_errors(self):
        with self.assertRaises(OIDCError):
            oidc_mod._jwk_public_key({"kty": "RSA"})
        with self.assertRaises(OIDCError):
            oidc_mod._jwk_public_key({"kty": "EC", "crv": "P-384"})
        with self.assertRaises(OIDCError):
            oidc_mod._jwk_public_key({"kty": "EC", "crv": "P-256"})
        with self.assertRaises(OIDCError):
            oidc_mod._jwk_public_key({"kty": "oct"})
        self.assertIsNotNone(oidc_mod._jwk_public_key(_rsa_jwk()))
        self.assertIsNotNone(oidc_mod._jwk_public_key(_ec_jwk()))

    def test_verify_jwt_signature_success_and_errors(self):
        token = _sign_rs256({"sub": "x"})
        header = {"alg": "RS256", "kid": "rsa-key"}
        oidc_mod._verify_jwt_signature(token, header, [_rsa_jwk()])

        ec_token = _sign_es256({"sub": "x"})
        oidc_mod._verify_jwt_signature(
            ec_token, {"alg": "ES256", "kid": "ec-key"}, [_ec_jwk()]
        )

        cases = [
            (token, {"alg": "none", "kid": "rsa-key"}, [_rsa_jwk()]),
            (token, {"alg": "RS256"}, [_rsa_jwk()]),
            (token, {"alg": "RS256", "kid": "other"}, [_rsa_jwk()]),
            ("a.b", {"alg": "RS256", "kid": "rsa-key"}, [_rsa_jwk()]),
            (token, {"alg": "ES256", "kid": "rsa-key"}, [_rsa_jwk()]),
            (ec_token, {"alg": "RS256", "kid": "ec-key"}, [_ec_jwk()]),
        ]
        for jwt, hdr, jwks in cases:
            with self.assertRaises(OIDCError):
                oidc_mod._verify_jwt_signature(jwt, hdr, jwks)

        # Signature encoding failure
        bad_sig = token.rsplit(".", 1)[0] + ".!!!"
        with self.assertRaises(OIDCError):
            oidc_mod._verify_jwt_signature(
                bad_sig, {"alg": "RS256", "kid": "rsa-key"}, [_rsa_jwk()]
            )

        # ES256 wrong signature length
        header = {"alg": "ES256", "kid": "rsa-key"}
        short = token.rsplit(".", 1)[0] + "." + _b64url(b"short")
        with self.assertRaises(OIDCError):
            oidc_mod._verify_jwt_signature(
                short, header, [dict(_rsa_jwk(), kty="EC", crv="P-256", x=_b64url(_int_bytes(EC_KEY.public_key().public_numbers().x)), y=_b64url(_int_bytes(EC_KEY.public_key().public_numbers().y)))]
            )

        # Invalid RSA signature
        tampered = token[:-4] + ("AAAA" if not token.endswith("AAAA") else "BBBB")
        with self.assertRaises(OIDCError):
            oidc_mod._verify_jwt_signature(
                tampered, {"alg": "RS256", "kid": "rsa-key"}, [_rsa_jwk()]
            )


class UrlAndStatusTest(ProviderCase):
    async def test_authorization_url_variants(self):
        provider = oidc
        self._set(agent_oidc_authorization_url="http://idp/authorize")
        self.assertEqual(provider._authorization_url(), "http://idp/authorize")

        config._runtime_overrides.pop("agent_oidc_authorization_url")
        self._set(agent_oidc_public_base_url="http://public/")
        self.assertEqual(
            provider._authorization_url(), "http://public/application/o/authorize/"
        )
        config._runtime_overrides.pop("agent_oidc_public_base_url")

        self._set(agent_oidc_issuer="https://idp/application/o/app/")
        self.assertEqual(
            provider._authorization_url(),
            "https://idp/application/o/authorize/",
        )
        self._set(agent_oidc_issuer="https://idp")
        self.assertEqual(provider._authorization_url(), "https://idp/authorize/")
        config._runtime_overrides.pop("agent_oidc_issuer")
        self.assertEqual(provider._authorization_url(), "")

    async def test_availability_properties_and_status(self):
        self.assertFalse(oidc.configured)
        self.assertFalse(oidc.device_flow_available)
        self.assertFalse(oidc.browser_login_available)
        self._set(
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
            agent_oidc_device_authorization_url="http://idp/device",
        )
        self.assertTrue(oidc.configured)
        self.assertTrue(oidc.device_flow_available)
        self.assertTrue(oidc.browser_login_available)

        status = await oidc.status()
        self.assertTrue(status["configured"])
        self.assertFalse(status["authenticated"])
        self.assertEqual(status["source"], "")
        self.assertIsNone(status["expires_at"])
        self.assertEqual(oidc.session_marker(), "")

        oidc._state = TokenState(access_token="t", expires_at=time.time() + 100, source="device")
        status2 = await oidc.status()
        self.assertTrue(status2["authenticated"])
        self.assertEqual(status2["source"], "device")

        oidc._session_token = "marker"
        self.assertEqual(oidc.session_marker(), "marker")
        oidc.logout()
        self.assertEqual(oidc.session_marker(), "")

    async def test_auth_headers_empty(self):
        self._set(agent_oidc_token="")
        self.assertEqual(await oidc.auth_headers(), {})


class TokenFlowTest(ProviderCase):
    async def test_static_and_force(self):
        self._set(agent_oidc_token="static")
        self.assertEqual(await oidc.get_token(force=True), "static")

    async def test_user_refresh_success_and_failure(self):
        self._set(
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
            agent_oidc_client_secret="secret",
        )
        oidc._user_state = TokenState(refresh_token="refresh")
        with patch.object(
            oidc,
            "_request_token",
            AsyncMock(return_value={"access_token": "fresh", "expires_in": 3600}),
        ):
            self.assertEqual(await oidc.get_token(), "fresh")
            self.assertEqual(oidc._user_state.refresh_token, "refresh")

        oidc._user_state = TokenState(refresh_token="refresh")
        with patch.object(
            oidc, "_request_token", AsyncMock(side_effect=RuntimeError("refresh failed"))
        ):
            self.assertEqual(await oidc.get_token(), "")
        self.assertEqual(oidc._user_state.error, "refresh failed")

    async def test_no_credentials_paths(self):
        self.assertEqual(await oidc.get_token(), "")
        oidc._state = TokenState(access_token="cached", expires_at=time.time() + 100)
        self.assertEqual(await oidc.get_token(), "cached")

    async def test_client_credentials_failure(self):
        self._set(
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
            agent_oidc_client_secret="secret",
            agent_oidc_audience="aud",
            agent_oidc_scope="",
        )
        with patch.object(
            oidc, "_request_token", AsyncMock(side_effect=RuntimeError("down"))
        ):
            self.assertEqual(await oidc.get_token(), "")
        self.assertEqual(oidc._state.error, "down")

    async def test_request_token_fallback_and_errors(self):
        client = fake_client(
            FakeResponse(status_code=401),
            FakeResponse(payload={"access_token": "body", "expires_in": "bad"}),
        )
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
            payload = await oidc._request_token(
                "http://idp/token",
                data={"grant_type": "x"},
                client_id="a",
                client_secret="s",
            )
        self.assertEqual(payload["access_token"], "body")

        client2 = fake_client(
            FakeResponse(status_code=500), FakeResponse(status_code=500)
        )
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client2):
            with self.assertRaises(OIDCError):
                await oidc._request_token(
                    "http://idp/token",
                    data={},
                    client_id="a",
                    client_secret="s",
                )

        client3 = fake_client(FakeResponse(payload={}))
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client3):
            with self.assertRaises(OIDCError):
                await oidc._request_token(
                    "http://idp/token",
                    data={},
                    client_id="a",
                    client_secret="s",
                )

    async def test_store_helpers(self):
        oidc._store({"access_token": "t", "expires_in": "bad"}, source="x")
        self.assertEqual(oidc._state.access_token, "t")
        self.assertEqual(oidc._state.source, "x")

        oidc._user_state = TokenState(refresh_token="old")
        oidc._store_user({"access_token": "u", "expires_in": "bad"}, subject="subj")
        self.assertEqual(oidc._user_state.subject, "subj")
        self.assertEqual(oidc._user_state.refresh_token, "old")


class LoginFlowTest(ProviderCase):
    async def test_begin_login_errors_and_next_path(self):
        with self.assertRaises(OIDCError):
            await oidc.begin_login("http://cb")

        self._set(
            agent_oidc_authorization_url="http://idp/authorize",
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
            agent_oidc_audience="aud",
        )
        url = await oidc.begin_login("http://cb", next_path="not/relative")
        self.assertEqual(oidc._login.next_path, "/")
        self.assertIn("audience=aud", url)

    async def test_complete_login_errors(self):
        with self.assertRaises(OIDCError):
            await oidc.complete_login("code", "state")

        oidc._login = LoginFlow("s", "n", "v", "http://cb", time.time() + 100)
        with self.assertRaises(OIDCError):
            await oidc.complete_login("code", "wrong")

        oidc._login = LoginFlow("s", "n", "v", "http://cb", time.time() - 1)
        with self.assertRaises(OIDCError):
            await oidc.complete_login("code", "s")
        self.assertIsNone(oidc._login)

        oidc._login = LoginFlow("s", "n", "v", "http://cb", time.time() + 100)
        with self.assertRaises(OIDCError):
            await oidc.complete_login("code", "s")

        self._set(
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
        )
        with patch.object(
            oidc,
            "_request_token",
            AsyncMock(return_value={}),
        ):
            with self.assertRaises(OIDCError):
                await oidc.complete_login("code", "s")

    async def test_complete_login_success(self):
        self._set(
            agent_oidc_token_url="http://idp/token",
            agent_oidc_client_id="agent",
            agent_oidc_client_secret="secret",
        )
        oidc._login = LoginFlow("s", "n", "v", "http://cb", time.time() + 100, "/next")
        with (
            patch.object(
                oidc,
                "_request_token",
                AsyncMock(return_value={"access_token": "u", "id_token": "id", "expires_in": 60}),
            ),
            patch.object(
                oidc,
                "_validate_id_token",
                AsyncMock(return_value={"email": "a@b.c"}),
            ),
        ):
            result = await oidc.complete_login("code", "s")
        self.assertEqual(result["status"], "authorized")
        self.assertEqual(result["subject"], "a@b.c")
        self.assertEqual(result["next_path"], "/next")
        self.assertIsNone(oidc._login)
        self.assertTrue(oidc._session_token)


class JwksAndValidationTest(ProviderCase):
    async def test_fetch_jwks_requires_issuer_and_uses_cache(self):
        with self.assertRaises(OIDCError):
            await oidc._fetch_jwks()

        self._set(agent_oidc_issuer="https://idp")
        oidc._jwks_cache["https://idp"] = (time.time() + 100, [_rsa_jwk()])
        self.assertEqual(await oidc._fetch_jwks(), [_rsa_jwk()])

    async def test_fetch_jwks_error_paths(self):
        self._set(agent_oidc_issuer="https://idp")
        cases = [
            fake_client(get_responses=[FakeResponse(status_code=500)]),
            fake_client(get_responses=[FakeResponse(payload={})]),
            fake_client(
                get_responses=[
                    FakeResponse(payload={"jwks_uri": "http://idp/jwks"}),
                    FakeResponse(status_code=500),
                ]
            ),
            fake_client(
                get_responses=[
                    FakeResponse(payload={"jwks_uri": "http://idp/jwks"}),
                    FakeResponse(payload={"keys": [1, 2]}),
                ]
            ),
        ]
        for client in cases:
            oidc._jwks_cache.clear()
            with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
                with self.assertRaises(OIDCError):
                    await oidc._fetch_jwks()

        client = fake_client()
        client.get = AsyncMock(
            side_effect=[
                FakeResponse(payload={"jwks_uri": "http://idp/jwks"}),
                MagicMock(status_code=200, json=MagicMock(side_effect=ValueError("bad json"))),
            ]
        )
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
            with self.assertRaises(OIDCError):
                await oidc._fetch_jwks()

        client2 = fake_client()
        client2.get = AsyncMock(
            side_effect=[
                MagicMock(
                    status_code=200,
                    json=MagicMock(side_effect=ValueError("bad json")),
                )
            ]
        )
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client2):
            with self.assertRaises(OIDCError):
                await oidc._fetch_jwks()

    async def test_validate_id_token_all_errors(self):
        self._set(
            agent_oidc_issuer="https://idp",
            agent_oidc_client_id="agent",
        )
        jwks = [_rsa_jwk()]
        claims = {"iss": "https://idp", "aud": "agent", "exp": time.time() + 100, "nonce": "n"}

        with self.assertRaises(OIDCError):
            await oidc._validate_id_token("")

        async def run(token, nonce="n"):
            with patch.object(oidc, "_fetch_jwks", AsyncMock(return_value=jwks)):
                return await oidc._validate_id_token(token, expected_nonce=nonce)

        bad_issuer = _sign_rs256(dict(claims, iss="https://other"))
        with self.assertRaises(OIDCError):
            await run(bad_issuer)

        config._runtime_overrides.pop("agent_oidc_issuer")
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(claims))
        self._set(agent_oidc_issuer="https://idp")

        config._runtime_overrides.pop("agent_oidc_client_id")
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(claims))
        self._set(agent_oidc_client_id="agent")

        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, aud="other")))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, aud=["other"])))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, aud=["agent", "other"], azp="x")))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256({k: v for k, v in claims.items() if k != "exp"}))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, exp="bad")))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, exp=time.time() - 10)))
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(claims), nonce="")
        with self.assertRaises(OIDCError):
            await run(_sign_rs256(dict(claims, nonce="other")))

        ok = await run(_sign_rs256(dict(claims, aud=["agent"])))
        self.assertEqual(ok["nonce"], "n")


class DeviceFlowTest(ProviderCase):
    async def test_start_errors_and_success(self):
        with self.assertRaises(OIDCError):
            await oidc.start_device_flow()

        self._set(
            agent_oidc_device_authorization_url="http://idp/device",
            agent_oidc_client_id="agent",
            agent_oidc_audience="aud",
        )
        client = fake_client(FakeResponse(status_code=400))
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
            with self.assertRaises(OIDCError):
                await oidc.start_device_flow()

        client2 = fake_client(FakeResponse(payload={}))
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client2):
            with self.assertRaises(OIDCError):
                await oidc.start_device_flow()

        client3 = fake_client(
            FakeResponse(
                payload={
                    "device_code": "dc",
                    "user_code": "123",
                    "verification_uri": "http://inner/device",
                    "expires_in": "bad",
                    "interval": "bad",
                }
            )
        )
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client3):
            started = await oidc.start_device_flow()
        self.assertEqual(started["interval"], 5)
        self.assertEqual(started["expires_in"], 600)
        self.assertEqual(oidc._device.interval, 5)

    async def test_poll_errors_and_statuses(self):
        with self.assertRaises(OIDCError):
            await oidc.poll_device_flow()

        from app.auth.oidc import DeviceFlow

        oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent")
        with self.assertRaises(OIDCError):
            await oidc.poll_device_flow("other")

        oidc._device = DeviceFlow("dc", 5, time.time() - 1, "agent")
        self.assertEqual((await oidc.poll_device_flow())["status"], "expired")
        self.assertIsNone(oidc._device)

        oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent")
        with self.assertRaises(OIDCError):
            await oidc.poll_device_flow()

        self._set(agent_oidc_token_url="http://idp/token")
        for error, status in (
            ("authorization_pending", "authorization_pending"),
            ("slow_down", "slow_down"),
            ("expired_token", "expired"),
            ("access_denied", "denied"),
        ):
            oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent")
            client = fake_client(FakeResponse(status_code=400, payload={"error": error}))
            with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
                result = await oidc.poll_device_flow()
            self.assertEqual(result["status"], status)

        oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent")
        client = fake_client(FakeResponse(status_code=400, payload={"error": "other"}))
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client):
            with self.assertRaises(OIDCError):
                await oidc.poll_device_flow()

        oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent", "secret")
        client2 = fake_client(FakeResponse(payload={"access_token": "device-token", "expires_in": 60}))
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client2):
            result = await oidc.poll_device_flow("dc")
        self.assertEqual(result["status"], "authorized")
        self.assertEqual(oidc._state.access_token, "device-token")
        self.assertIsNone(oidc._device)

        # Non-JSON error response body
        oidc._device = DeviceFlow("dc", 5, time.time() + 100, "agent")
        bad = FakeResponse(status_code=500)
        bad.json = MagicMock(side_effect=ValueError("bad"))
        client3 = fake_client(bad)
        with patch("app.auth.oidc.httpx.AsyncClient", return_value=client3):
            with self.assertRaises(OIDCError):
                await oidc.poll_device_flow()


if __name__ == "__main__":
    unittest.main()
