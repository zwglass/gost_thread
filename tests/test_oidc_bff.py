"""Tests for the Gateway's server-side OIDC authorization-code flow."""

from __future__ import annotations

import time
import unittest
from urllib.parse import parse_qs, urlsplit

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from gost_thread.http_api.auth import AuthPrincipal
from gost_thread.http_api.oidc_bff import OIDCBFFClient


class MappingVerifier:
    def verify(self, token: str) -> AuthPrincipal:
        if token != "access-token":
            raise ValueError("unexpected access token")
        return AuthPrincipal(
            issuer="https://id.example.com/realms/main",
            subject="user-a",
            display_name="User A",
            roles=("viewer",),
            method="oidc",
        )


class StaticJWK:
    def __init__(self, key: object) -> None:
        self.key = key


class OIDCBFFClientTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self.issuer = "https://id.example.com/realms/main"
        self.client_id = "ai-platform-web"
        self.nonce = ""
        self.private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        self.public_key = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self.client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._respond),
        )
        self.bff = OIDCBFFClient(
            issuer=self.issuer,
            audience="ai-platform-api",
            client_id=self.client_id,
            redirect_uri=(
                "https://gateway.example/api/v1/gateway/callback"
            ),
            scope="openid profile email",
            jwks_url="https://id.example.com/certs",
            authorized_party=self.client_id,
            verifier=MappingVerifier(),
            http_client=self.client,
        )

    async def asyncTearDown(self) -> None:
        await self.client.aclose()

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith(
            "/.well-known/openid-configuration"
        ):
            return httpx.Response(
                200,
                json={
                    "authorization_endpoint": (
                        "https://id.example.com/authorize"
                    ),
                    "token_endpoint": (
                        "https://id.example.com/token"
                    ),
                    "jwks_uri": "https://id.example.com/certs",
                    "end_session_endpoint": (
                        "https://id.example.com/logout"
                    ),
                },
            )
        if request.url.path == "/token":
            now = int(time.time())
            id_token = jwt.encode(
                {
                    "iss": self.issuer,
                    "aud": self.client_id,
                    "azp": self.client_id,
                    "sub": "user-a",
                    "nonce": self.nonce,
                    "iat": now,
                    "exp": now + 300,
                },
                self.private_key,
                algorithm="RS256",
            )
            return httpx.Response(
                200,
                json={
                    "access_token": "access-token",
                    "refresh_token": "refresh-token",
                    "id_token": id_token,
                    "token_type": "Bearer",
                    "expires_in": 300,
                },
            )
        return httpx.Response(404)

    async def test_begin_login_uses_state_nonce_and_pkce(self) -> None:
        request = await self.bff.begin_login(return_to="/nodes")
        parsed = urlsplit(request.authorization_url)
        query = parse_qs(parsed.query)

        self.assertEqual(
            f"{parsed.scheme}://{parsed.netloc}{parsed.path}",
            "https://id.example.com/authorize",
        )
        self.assertEqual(query["state"], [request.state])
        self.assertEqual(query["nonce"], [request.nonce])
        self.assertEqual(query["code_challenge_method"], ["S256"])
        self.assertNotIn("code_verifier", query)
        self.assertTrue(request.code_verifier)

    async def test_code_exchange_keeps_tokens_on_the_server(self) -> None:
        login = await self.bff.begin_login(return_to=None)
        self.nonce = login.nonce
        self.bff._jwks_client = type(
            "JWKClient",
            (),
            {
                "get_signing_key_from_jwt": lambda _self, _token: (
                    StaticJWK(self.public_key)
                )
            },
        )()

        token_set = await self.bff.exchange_code(
            code="authorization-code",
            code_verifier=login.code_verifier,
            nonce=login.nonce,
        )

        self.assertEqual(token_set.access_token, "access-token")
        self.assertEqual(token_set.refresh_token, "refresh-token")
        self.assertIsNotNone(token_set.id_token)
        self.assertEqual(token_set.principal.subject, "user-a")

