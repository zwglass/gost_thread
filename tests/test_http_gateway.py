"""Tests for the identity-aware API gateway and signed node requests."""

from __future__ import annotations

import asyncio
import hashlib
import tempfile
import time
import unittest
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest import mock

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi.testclient import TestClient

from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    MiningStatus,
    ServiceStatus,
)
from gost_thread.base_apis.baseapi_install_miners import MinerArtifact
from gost_thread.http_api import APISettings, create_app
from gost_thread.http_api.auth import (
    AuthPrincipal,
    AuthenticationError,
    OIDCVerifier,
)
from gost_thread.http_api.gateway_session import GatewaySessionManager
from gost_thread.http_api.gateway_store import GatewayStore
from gost_thread.http_api.oidc_bff import (
    OIDCLoginRequest,
    OIDCTokenSet,
)
from gost_thread.http_api.request_signature import sign_request
from gost_thread.http_api.settings import APIRole


def mining_status() -> MiningStatus:
    services = tuple(
        ServiceStatus(
            name=name,
            load_state="loaded",
            active_state="active",
            sub_state="running",
            unit_file_state="enabled",
            main_pid=123,
        )
        for name in DEFAULT_SERVICE_NAMES
    )
    return MiningStatus(
        services=services,
        queried_at=datetime(2026, 12, 8, tzinfo=UTC),
    )


class MappingVerifier:
    def __init__(self, principals: dict[str, AuthPrincipal]) -> None:
        self.principals = principals

    def verify(self, token: str) -> AuthPrincipal:
        try:
            return self.principals[token]
        except KeyError as exc:
            raise AuthenticationError("unknown test token") from exc


class StaticJWK:
    def __init__(self, key: object) -> None:
        self.key = key


class FakeCookieOIDCBFF:
    def __init__(self) -> None:
        self.login: OIDCLoginRequest | None = None
        self.refresh_calls = 0
        self.revoked: list[str] = []

    async def begin_login(self, *, return_to: str | None) -> OIDCLoginRequest:
        del return_to
        self.login = OIDCLoginRequest(
            transaction_id="transaction-id",
            state="oidc-state",
            nonce="oidc-nonce",
            code_verifier="pkce-verifier",
            authorization_url="https://id.example.com/authorize",
        )
        return self.login

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        nonce: str,
    ) -> OIDCTokenSet:
        self.assert_exchange(code, code_verifier, nonce)
        return self._token_set()

    async def refresh(self, refresh_token: str) -> OIDCTokenSet:
        self.refresh_calls += 1
        self.assert_refresh(refresh_token)
        return self._token_set(
            access_token="refreshed-access-token",
            refresh_token="refreshed-refresh-token",
        )

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)

    async def logout_url(self, id_token: str | None) -> str:
        self.assert_id_token(id_token)
        return "https://id.example.com/logout"

    @staticmethod
    def assert_exchange(code: str, code_verifier: str, nonce: str) -> None:
        assert code == "authorization-code"
        assert code_verifier == "pkce-verifier"
        assert nonce == "oidc-nonce"

    @staticmethod
    def assert_refresh(refresh_token: str) -> None:
        assert refresh_token == "refresh-token"

    @staticmethod
    def assert_id_token(id_token: str | None) -> None:
        assert id_token == "id-token"

    @staticmethod
    def _token_set(
        *,
        access_token: str = "access-token",
        refresh_token: str = "refresh-token",
    ) -> OIDCTokenSet:
        return OIDCTokenSet(
            access_token=access_token,
            refresh_token=refresh_token,
            id_token="id-token",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            principal=AuthPrincipal(
                issuer="https://id.example.com",
                subject="cookie-user",
                display_name="Cookie User",
                roles=("viewer",),
                method="oidc",
            ),
        )


class OIDCVerifierTests(unittest.TestCase):
    def setUp(self) -> None:
        self.issuer = "https://id.example.com"
        self.audience = "gost-thread-gateway"
        self.private_key = rsa.generate_private_key(
            public_exponent=65537,
            key_size=2048,
        )
        self.public_key = self.private_key.public_key().public_bytes(
            serialization.Encoding.PEM,
            serialization.PublicFormat.SubjectPublicKeyInfo,
        )
        self.verifier = self.make_verifier()

    def make_verifier(
        self,
        *,
        roles_claim: str = "groups",
        authorized_party: str | None = None,
    ) -> OIDCVerifier:
        verifier = OIDCVerifier(
            issuer=self.issuer,
            audience=self.audience,
            jwks_url="https://id.example.com/jwks",
            algorithms=("RS256",),
            roles_claim=roles_claim,
            authorized_party=authorized_party,
        )
        verifier._jwks_client = mock.Mock(
            get_signing_key_from_jwt=lambda _token: StaticJWK(
                self.public_key
            )
        )
        return verifier

    def token(self, **overrides: object) -> str:
        now = int(time.time())
        claims: dict[str, object] = {
            "iss": self.issuer,
            "aud": self.audience,
            "sub": "user-a",
            "iat": now,
            "exp": now + 60,
            "groups": ["gost-users"],
            "name": "User A",
        }
        claims.update(overrides)
        return jwt.encode(claims, self.private_key, algorithm="RS256")

    def test_valid_token_returns_verified_principal(self) -> None:
        principal = self.verifier.verify(self.token())

        self.assertEqual(principal.subject, "user-a")
        self.assertEqual(principal.display_name, "User A")
        self.assertEqual(principal.roles, ("gost-users",))

    def test_wrong_audience_and_expired_token_are_rejected(self) -> None:
        with self.assertRaises(AuthenticationError):
            self.verifier.verify(self.token(aud="another-api"))
        with self.assertRaises(AuthenticationError):
            self.verifier.verify(self.token(exp=int(time.time()) - 60))

    def test_nested_keycloak_realm_roles_are_verified(self) -> None:
        verifier = self.make_verifier(
            roles_claim="realm_access.roles",
        )

        principal = verifier.verify(
            self.token(
                realm_access={
                    "roles": ["operator", "viewer"],
                },
            )
        )

        self.assertEqual(principal.roles, ("operator", "viewer"))

    def test_authorized_party_is_enforced_when_configured(self) -> None:
        verifier = self.make_verifier(
            authorized_party="ai-platform-web",
        )

        principal = verifier.verify(
            self.token(azp="ai-platform-web"),
        )
        self.assertEqual(principal.subject, "user-a")

        with self.assertRaises(AuthenticationError):
            verifier.verify(self.token(azp="another-client"))


class GatewayAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.signing_key = "gateway-master-signing-key-" + "x" * 32
        self.settings = APISettings(
            config_dir=self.root / "config",
            project_dir=self.root,
            role=APIRole.GATEWAY,
            gateway_db=self.root / "gateway.sqlite3",
            gateway_signing_key=self.signing_key,
            gateway_url="https://gateway.example.com",
            gateway_allowed_node_hosts=("node.example",),
            cors_origins=("https://app.example.com",),
            timeout=5,
        )
        self.user_a = AuthPrincipal(
            issuer="https://id.example.com",
            subject="user-a",
            display_name="User A",
            roles=("gost-users",),
            method="oidc",
        )
        self.user_b = AuthPrincipal(
            issuer="https://id.example.com",
            subject="user-b",
            display_name="User B",
            roles=("gost-users",),
            method="oidc",
        )
        self.verifier = MappingVerifier(
            {
                "token-a": self.user_a,
                "token-b": self.user_b,
            }
        )
        self.service = mock.Mock()
        self.gateway_client = httpx.AsyncClient(
            transport=httpx.MockTransport(self._forward_to_node)
        )
        self.node_app = None
        self.app = create_app(
            self.settings,
            service=self.service,
            oidc_verifier=self.verifier,
            gateway_http_client=self.gateway_client,
        )
        self.client = TestClient(
            self.app,
            client=("127.0.0.1", 50000),
        )
        self.auth_a = {"Authorization": "Bearer token-a"}
        self.auth_b = {"Authorization": "Bearer token-b"}

    def tearDown(self) -> None:
        asyncio.run(self.gateway_client.aclose())
        self.temporary.cleanup()

    def enroll_node(self) -> tuple[str, str]:
        code_response = self.client.post(
            "/api/v1/gateway/enrollment-codes",
            headers=self.auth_a,
            json={"lifetime_seconds": 600},
        )
        self.assertEqual(code_response.status_code, 201)
        code = code_response.json()["data"]["code"]
        enrolled = self.client.post(
            "/api/v1/gateway/enroll",
            json={
                "code": code,
                "name": "Node A",
                "endpoint": "https://node.example",
            },
        )
        self.assertEqual(enrolled.status_code, 201)
        payload = enrolled.json()["data"]
        return payload["node_id"], payload["node_signing_key"]

    async def _forward_to_node(
        self,
        request: httpx.Request,
    ) -> httpx.Response:
        if self.node_app is None:
            return httpx.Response(
                503,
                json={"ok": False, "error": {"message": "node not set"}},
            )
        transport = httpx.ASGITransport(app=self.node_app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="https://node.example",
        ) as client:
            response = await client.request(
                request.method,
                request.url,
                headers=request.headers,
                content=request.content,
            )
        return httpx.Response(
            response.status_code,
            headers=response.headers,
            content=response.content,
        )

    def test_all_oidc_users_see_the_same_enrolled_nodes(self) -> None:
        node_id, signing_key = self.enroll_node()

        listed_a = self.client.get(
            "/api/v1/gateway/nodes",
            headers=self.auth_a,
        )
        listed_b = self.client.get(
            "/api/v1/gateway/nodes",
            headers=self.auth_b,
        )

        self.assertEqual(listed_a.status_code, 200)
        self.assertEqual(
            [node["id"] for node in listed_a.json()["data"]],
            [node_id],
        )
        self.assertEqual(listed_b.status_code, 200)
        self.assertEqual(
            [node["id"] for node in listed_b.json()["data"]],
            [node_id],
        )
        self.assertTrue(signing_key)

    def test_gateway_auth_config_is_public(self) -> None:
        settings = replace(
            self.settings,
            gateway_url="https://192.168.3.224:8766",
            oidc_issuer=(
                "https://192.168.3.224:8080/realms/ai-platform"
            ),
            oidc_audience="ai-platform-api",
            oidc_authorized_party="ai-platform-web",
            oidc_scope="openid profile email",
        )
        client = TestClient(
            create_app(
                settings,
                service=self.service,
                oidc_verifier=self.verifier,
                gateway_http_client=self.gateway_client,
            ),
            client=("192.168.3.100", 50000),
        )

        response = client.get(
            "/api/v1/gateway/auth-config",
            headers={"X-Request-ID": "auth-config-request"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["X-Request-ID"],
            "auth-config-request",
        )
        self.assertEqual(
            response.json(),
            {
                "ok": True,
                "data": {
                    "gateway_url": "https://192.168.3.224:8766",
                    "role": "gateway",
                    "oidc": {
                        "issuer": (
                            "https://192.168.3.224:8080/realms/"
                            "ai-platform"
                        ),
                        "client_id": "ai-platform-web",
                        "audience": "ai-platform-api",
                        "scope": "openid profile email",
                    },
                },
                "error": None,
                "request_id": "auth-config-request",
            },
        )

    def test_gateway_auth_config_derives_url_from_request(self) -> None:
        settings = replace(
            self.settings,
            gateway_url=None,
            oidc_issuer="https://192.168.3.224:8080/realms/ai-platform",
            oidc_audience="ai-platform-api",
            oidc_authorized_party="ai-platform-web",
            oidc_scope="openid profile email",
        )
        client = TestClient(
            create_app(
                settings,
                service=self.service,
                oidc_verifier=self.verifier,
                gateway_http_client=self.gateway_client,
            ),
            base_url="https://192.168.3.224:8766",
        )

        response = client.get("/api/v1/gateway/auth-config")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json()["data"]["gateway_url"],
            "https://192.168.3.224:8766",
        )

    def test_cookie_session_login_business_refresh_and_logout(self) -> None:
        settings = replace(
            self.settings,
            oidc_issuer="https://id.example.com",
            oidc_audience="ai-platform-api",
            oidc_client_id="ai-platform-web",
            oidc_redirect_uri=(
                "https://gateway.example.com/api/v1/gateway/callback"
            ),
            oidc_post_logout_redirect_uri="https://app.example.com/",
            session_encryption_key="session-key-" + "s" * 32,
            cors_allow_credentials=True,
        )
        bff = FakeCookieOIDCBFF()
        store = GatewayStore(self.root / "cookie-gateway.sqlite3")
        manager = GatewaySessionManager(
            settings=settings,
            store=store,
            oidc_bff=bff,  # type: ignore[arg-type]
        )
        app = create_app(
            settings,
            service=self.service,
            oidc_bff=bff,  # type: ignore[arg-type]
            session_manager=manager,
            gateway_store=store,
            gateway_http_client=self.gateway_client,
        )
        client = TestClient(
            app,
            base_url="https://gateway.example.com",
            client=("192.168.3.100", 50000),
        )

        rejected_return = client.get(
            "/api/v1/gateway/login",
            params={"return_to": "https://attacker.example/steal"},
            follow_redirects=False,
        )
        self.assertEqual(rejected_return.status_code, 422)

        login = client.get(
            "/api/v1/gateway/login",
            params={"return_to": "/nodes"},
            follow_redirects=False,
        )

        self.assertEqual(login.status_code, 302)
        self.assertEqual(
            login.headers["Location"],
            "https://id.example.com/authorize",
        )
        transaction_cookie = login.headers["Set-Cookie"]
        self.assertIn("__Host-gost_oidc=", transaction_cookie)
        self.assertIn("HttpOnly", transaction_cookie)
        self.assertIn("Secure", transaction_cookie)
        self.assertIn("SameSite=none", transaction_cookie)

        wrong_state = client.get(
            "/api/v1/gateway/callback",
            params={
                "code": "authorization-code",
                "state": "wrong-state",
            },
            follow_redirects=False,
        )
        self.assertEqual(wrong_state.status_code, 400)

        callback = client.get(
            "/api/v1/gateway/callback",
            params={
                "code": "authorization-code",
                "state": "oidc-state",
            },
            follow_redirects=False,
        )

        self.assertEqual(callback.status_code, 303)
        self.assertEqual(
            callback.headers["Location"],
            "https://app.example.com/nodes",
        )
        callback_cookies = "\n".join(
            callback.headers.get_list("set-cookie")
        )
        self.assertIn("__Host-gost_session=", callback_cookies)
        self.assertIn("HttpOnly", callback_cookies)
        self.assertIn("__Host-gost_csrf=", callback_cookies)
        self.assertNotIn("access-token", callback.text)

        replay = client.get(
            "/api/v1/gateway/callback",
            params={
                "code": "authorization-code",
                "state": "oidc-state",
            },
            follow_redirects=False,
        )
        self.assertEqual(replay.status_code, 400)

        session = client.get("/api/v1/gateway/session")
        self.assertEqual(session.status_code, 200)
        session_data = session.json()["data"]
        self.assertTrue(session_data["authenticated"])
        self.assertEqual(
            session_data["user"]["subject"],
            "cookie-user",
        )
        csrf_token = session_data["csrf_token"]
        self.assertTrue(csrf_token)

        business = client.get("/api/v1/gateway/nodes")
        self.assertEqual(business.status_code, 200)

        missing_csrf = client.post(
            "/api/v1/gateway/enrollment-codes",
            json={"lifetime_seconds": 600},
        )
        self.assertEqual(missing_csrf.status_code, 403)

        created = client.post(
            "/api/v1/gateway/enrollment-codes",
            headers={
                "X-CSRF-Token": csrf_token,
                "Origin": "https://app.example.com",
            },
            json={"lifetime_seconds": 600},
        )
        self.assertEqual(created.status_code, 201)

        refreshed = client.post(
            "/api/v1/gateway/session/refresh",
            headers={
                "X-CSRF-Token": csrf_token,
                "Origin": "https://app.example.com",
            },
        )
        self.assertEqual(refreshed.status_code, 200)
        self.assertEqual(bff.refresh_calls, 1)

        logout = client.post(
            "/api/v1/gateway/logout",
            headers={
                "X-CSRF-Token": csrf_token,
                "Origin": "https://app.example.com",
            },
        )
        self.assertEqual(logout.status_code, 200)
        self.assertEqual(
            logout.json()["data"]["logout_url"],
            "https://id.example.com/logout",
        )
        self.assertEqual(bff.revoked, ["refreshed-refresh-token"])
        after_logout = client.get("/api/v1/gateway/session")
        self.assertFalse(
            after_logout.json()["data"]["authenticated"]
        )

    def test_shared_enrollment_key_can_refresh_the_same_node(self) -> None:
        shared_key = "shared-enrollment-" + "s" * 32
        settings = replace(
            self.settings,
            gateway_enrollment_code=shared_key,
        )
        client = TestClient(
            create_app(
                settings,
                service=self.service,
                oidc_verifier=self.verifier,
                gateway_http_client=self.gateway_client,
            ),
            client=("127.0.0.1", 50000),
        )
        request = {
            "code": shared_key,
            "name": "Node Shared",
            "endpoint": "https://node.example",
        }

        first = client.post("/api/v1/gateway/enroll", json=request)
        second = client.post("/api/v1/gateway/enroll", json=request)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 201)
        self.assertEqual(
            first.json()["data"]["enrollment_method"],
            "shared-key",
        )
        self.assertEqual(
            first.json()["data"]["node_id"],
            second.json()["data"]["node_id"],
        )
        listed = client.get(
            "/api/v1/gateway/nodes",
            headers=self.auth_a,
        )
        self.assertEqual(len(listed.json()["data"]), 1)

    def test_gateway_accepts_any_configured_required_role(self) -> None:
        viewer = AuthPrincipal(
            issuer="https://id.example.com",
            subject="viewer-user",
            display_name="Viewer User",
            roles=("viewer",),
            method="oidc",
        )
        unrelated = AuthPrincipal(
            issuer="https://id.example.com",
            subject="unrelated-user",
            display_name="Unrelated User",
            roles=("unrelated",),
            method="oidc",
        )
        settings = replace(
            self.settings,
            oidc_required_roles=("admin", "operator", "viewer"),
        )
        app = create_app(
            settings,
            service=self.service,
            oidc_verifier=MappingVerifier(
                {
                    "viewer-token": viewer,
                    "unrelated-token": unrelated,
                }
            ),
            gateway_http_client=self.gateway_client,
        )
        client = TestClient(app, client=("127.0.0.1", 50000))

        response = client.get(
            "/api/v1/gateway/me",
            headers={"Authorization": "Bearer viewer-token"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["data"]["roles"], ["viewer"])
        denied = client.get(
            "/api/v1/gateway/me",
            headers={"Authorization": "Bearer unrelated-token"},
        )
        self.assertEqual(denied.status_code, 403)

    def test_verified_ips_endpoint_returns_all_active_node_ips(self) -> None:
        first_id, _first_key = self.enroll_node()
        second_id, _second_key = self.enroll_node()
        dns_record = (
            2,
            1,
            6,
            "",
            ("10.0.0.21", 443),
        )

        with mock.patch(
            "gost_thread.http_api.app.socket.getaddrinfo",
            return_value=[dns_record],
        ):
            response = self.client.get(
                "/api/v1/auth/verified-ips",
                headers=self.auth_b,
            )

        self.assertEqual(response.status_code, 200)
        payload = response.json()["data"]
        self.assertEqual(payload["verified_ips"], ["10.0.0.21"])
        self.assertEqual(payload["node_count"], 2)
        self.assertEqual(
            {node["node_id"] for node in payload["nodes"]},
            {first_id, second_id},
        )
        self.assertEqual(
            payload["allowed_node_hosts"],
            ["node.example"],
        )

    def test_verified_ips_endpoint_requires_oidc_identity(self) -> None:
        response = self.client.get("/api/v1/auth/verified-ips")

        self.assertEqual(response.status_code, 401)

    def test_oidc_user_cannot_call_gateway_host_backend_api(self) -> None:
        response = self.client.get(
            "/api/v1/status",
            headers=self.auth_a,
        )

        self.assertEqual(response.status_code, 401)

    def test_enrollment_rejects_node_host_outside_allowlist(self) -> None:
        code_response = self.client.post(
            "/api/v1/gateway/enrollment-codes",
            headers=self.auth_a,
        )
        code = code_response.json()["data"]["code"]

        response = self.client.post(
            "/api/v1/gateway/enroll",
            json={
                "code": code,
                "name": "SSRF target",
                "endpoint": "https://metadata.example",
            },
        )

        self.assertEqual(response.status_code, 422)

    def test_gateway_cors_only_allows_shared_frontend(self) -> None:
        allowed = self.client.options(
            "/api/v1/gateway/nodes",
            headers={
                "Origin": "https://app.example.com",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )
        denied = self.client.options(
            "/api/v1/gateway/nodes",
            headers={
                "Origin": "https://attacker.example",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "authorization",
            },
        )

        self.assertEqual(allowed.status_code, 200)
        self.assertEqual(
            allowed.headers["Access-Control-Allow-Origin"],
            "https://app.example.com",
        )
        self.assertEqual(
            allowed.headers["Access-Control-Allow-Credentials"],
            "true",
        )
        self.assertEqual(denied.status_code, 400)
        self.assertNotIn("Access-Control-Allow-Origin", denied.headers)

    def test_enrollment_code_cannot_be_reused(self) -> None:
        code_response = self.client.post(
            "/api/v1/gateway/enrollment-codes",
            headers=self.auth_a,
        )
        code = code_response.json()["data"]["code"]
        request = {
            "code": code,
            "name": "Node A",
            "endpoint": "https://node.example",
        }

        first = self.client.post("/api/v1/gateway/enroll", json=request)
        second = self.client.post("/api/v1/gateway/enroll", json=request)

        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.status_code, 400)

    def test_gateway_proxies_signed_request_to_node(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        node_settings = APISettings(
            config_dir=self.root / "node-config",
            project_dir=self.root,
            role=APIRole.NODE,
            node_id=node_id,
            node_signing_key=node_signing_key,
            gateway_url="https://gateway.example.com",
            timeout=5,
        )
        node_service = mock.Mock()
        node_service.status.return_value = mining_status()
        self.node_app = create_app(node_settings, service=node_service)

        response = self.client.get(
            f"/api/v1/gateway/nodes/{node_id}/proxy/status",
            headers=self.auth_a,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["data"]["mining_running"])
        node_service.status.assert_called_once_with(None)

    def test_gateway_proxies_json_body_for_node_operation(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        node_settings = APISettings(
            config_dir=self.root / "node-config",
            project_dir=self.root,
            role=APIRole.NODE,
            node_id=node_id,
            node_signing_key=node_signing_key,
            timeout=5,
        )
        node_service = mock.Mock()
        node_service.start_miner.return_value = {
            "succeeded": True,
            "status": "running",
        }
        self.node_app = create_app(node_settings, service=node_service)

        response = self.client.post(
            f"/api/v1/gateway/nodes/{node_id}/proxy/miners/start",
            headers=self.auth_a,
            json={},
        )

        self.assertEqual(response.status_code, 200)
        node_service.start_miner.assert_called_once_with(
            pool=None,
            miner=None,
            miner_args=[],
        )

    def test_gateway_returns_cached_shape_for_all_miner_statuses(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        node_settings = APISettings(
            config_dir=self.root / "node-config",
            project_dir=self.root,
            role=APIRole.NODE,
            node_id=node_id,
            node_signing_key=node_signing_key,
            timeout=5,
        )
        node_service = mock.Mock()
        node_service.status.return_value = replace(
            mining_status(),
            node_id=node_id,
            active_pool="peryn",
            active_miner="onezerominer",
        )
        self.node_app = create_app(node_settings, service=node_service)

        response = self.client.get(
            "/api/v1/gateway/miner-statuses",
            headers=self.auth_a,
        )

        self.assertEqual(response.status_code, 200)
        nodes = response.json()["data"]["nodes"]
        self.assertEqual(len(nodes), 1)
        self.assertTrue(nodes[0]["reachable"])
        self.assertTrue(nodes[0]["mining_running"])
        self.assertEqual(nodes[0]["active_pool"], "peryn")
        self.assertEqual(nodes[0]["active_miner"], "onezerominer")
        snapshot = self.app.state.api.gateway_store.get_node_status(node_id)
        self.assertIsNotNone(snapshot)
        assert snapshot is not None
        self.assertTrue(snapshot.reachable)

    def test_gateway_typed_command_proxies_and_refreshes_status(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        node_settings = APISettings(
            config_dir=self.root / "node-config",
            project_dir=self.root,
            role=APIRole.NODE,
            node_id=node_id,
            node_signing_key=node_signing_key,
            timeout=5,
        )
        node_service = mock.Mock()
        node_service.start_miner.return_value = {
            "succeeded": True,
            "status": "started",
        }
        node_service.status.return_value = mining_status()
        self.node_app = create_app(node_settings, service=node_service)

        response = self.client.post(
            f"/api/v1/gateway/nodes/{node_id}/miners/start",
            headers=self.auth_a,
            json={"pool": "peryn", "miner": "onezerominer"},
        )

        self.assertEqual(response.status_code, 200)
        node_service.start_miner.assert_called_once_with(
            pool="peryn",
            miner="onezerominer",
            miner_args=[],
        )
        node_service.status.assert_called_once_with(None)

    def test_machine_identity_resolves_and_downloads_miner_artifact(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        payload = b"signed miner artifact"
        digest = hashlib.sha256(payload).hexdigest()
        artifact_file = self.root / "srbminer.tar.gz"
        artifact_file.write_bytes(payload)
        artifact = MinerArtifact(
            miner_id="srbminer",
            release_tag="v1.2.3",
            asset_name="SRBMiner-Multi-1-2-3-Linux.tar.gz",
            digest=digest,
            path=artifact_file,
            size=len(payload),
        )
        self.service.resolve_miner_artifact.return_value = artifact
        self.service.get_miner_artifact.return_value = artifact

        release_target = "/api/v1/gateway/miners/srbminer/release"
        release_signed = sign_request(
            secret=node_signing_key,
            method="GET",
            target=release_target,
            body=b"",
            node_id=node_id,
            user_identity=f"node:{node_id}",
        )
        release = self.client.get(
            release_target,
            headers=release_signed.headers,
        )

        self.assertEqual(release.status_code, 200)
        self.assertEqual(release.json()["data"]["sha256"], digest)
        self.service.resolve_miner_artifact.assert_called_once_with(
            "srbminer",
            asset_name=None,
        )

        artifact_target = (
            f"/api/v1/gateway/miners/srbminer/artifacts/{digest}"
        )
        artifact_signed = sign_request(
            secret=node_signing_key,
            method="GET",
            target=artifact_target,
            body=b"",
            node_id=node_id,
            user_identity=f"node:{node_id}",
        )
        downloaded = self.client.get(
            artifact_target,
            headers=artifact_signed.headers,
        )

        self.assertEqual(downloaded.status_code, 200)
        self.assertEqual(downloaded.content, payload)
        self.assertEqual(
            downloaded.headers["x-gost-asset-sha256"],
            digest,
        )

    def test_machine_artifact_routes_reject_missing_and_replayed_signatures(
        self,
    ) -> None:
        node_id, node_signing_key = self.enroll_node()
        payload = b"replay test"
        digest = hashlib.sha256(payload).hexdigest()
        artifact_file = self.root / "replay-test.tar.gz"
        artifact_file.write_bytes(payload)
        self.service.resolve_miner_artifact.return_value = MinerArtifact(
            miner_id="srbminer",
            release_tag="v1.2.3",
            asset_name="SRBMiner-Multi-1-2-3-Linux.tar.gz",
            digest=digest,
            path=artifact_file,
            size=len(payload),
        )
        target = "/api/v1/gateway/miners/srbminer/release"
        missing = self.client.get(target)
        self.assertEqual(missing.status_code, 401)

        signed = sign_request(
            secret=node_signing_key,
            method="GET",
            target=target,
            body=b"",
            node_id=node_id,
            user_identity=f"node:{node_id}",
        )
        self.assertEqual(
            self.client.get(target, headers=signed.headers).status_code,
            200,
        )
        replay = self.client.get(target, headers=signed.headers)
        self.assertEqual(replay.status_code, 401)

    def test_revoked_machine_cannot_request_artifacts(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        self.client.delete(
            f"/api/v1/gateway/nodes/{node_id}",
            headers=self.auth_a,
        )
        target = "/api/v1/gateway/miners/srbminer/release"
        signed = sign_request(
            secret=node_signing_key,
            method="GET",
            target=target,
            body=b"",
            node_id=node_id,
            user_identity=f"node:{node_id}",
        )

        response = self.client.get(target, headers=signed.headers)

        self.assertEqual(response.status_code, 403)

    def test_machine_signature_binds_artifact_query(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        target = "/api/v1/gateway/miners/srbminer/release"
        signed = sign_request(
            secret=node_signing_key,
            method="GET",
            target=target,
            body=b"",
            node_id=node_id,
            user_identity=f"node:{node_id}",
        )

        response = self.client.get(
            f"{target}?asset_name=tampered.tar.gz",
            headers=signed.headers,
        )

        self.assertEqual(response.status_code, 401)

    def test_any_oidc_user_can_proxy_and_revoke_a_verified_node(self) -> None:
        node_id, node_signing_key = self.enroll_node()
        node_settings = APISettings(
            config_dir=self.root / "node-config",
            project_dir=self.root,
            role=APIRole.NODE,
            node_id=node_id,
            node_signing_key=node_signing_key,
            timeout=5,
        )
        node_service = mock.Mock()
        node_service.status.return_value = mining_status()
        self.node_app = create_app(node_settings, service=node_service)

        proxied = self.client.get(
            f"/api/v1/gateway/nodes/{node_id}/proxy/status",
            headers=self.auth_b,
        )
        revoked = self.client.delete(
            f"/api/v1/gateway/nodes/{node_id}",
            headers=self.auth_b,
        )

        self.assertEqual(proxied.status_code, 200)
        self.assertEqual(revoked.status_code, 200)
        self.assertEqual(revoked.json()["data"]["status"], "revoked")
        verified = self.client.get(
            "/api/v1/auth/verified-ips",
            headers=self.auth_b,
        )
        self.assertEqual(verified.status_code, 200)
        self.assertEqual(verified.json()["data"]["verified_ips"], [])


class SignedNodeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.settings = APISettings(
            config_dir=root / "config",
            project_dir=root,
            role=APIRole.NODE,
            node_id="node-1",
            node_signing_key="node-secret-" + "x" * 32,
            timeout=5,
        )
        self.service = mock.Mock()
        self.service.status.return_value = mining_status()
        self.app = create_app(self.settings, service=self.service)
        self.client = TestClient(self.app)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_signed_request_is_accepted_once(self) -> None:
        signed = sign_request(
            secret="node-secret-" + "x" * 32,
            method="GET",
            target="/api/v1/status",
            body=b"",
            node_id="node-1",
            user_identity=(
                "https://id.example.com|user-a"
            ),
        )

        first = self.client.get("/api/v1/status", headers=signed.headers)
        replay = self.client.get("/api/v1/status", headers=signed.headers)

        self.assertEqual(first.status_code, 200)
        self.assertEqual(replay.status_code, 401)
        self.assertEqual(
            replay.json()["error"]["message"],
            "gateway request nonce was already used",
        )

    def test_node_rejects_sources_outside_gateway_allowlist(self) -> None:
        settings = replace(
            self.settings,
            gateway_allowed_sources=("10.0.0.0/24",),
        )
        app = create_app(settings, service=self.service)
        allowed = TestClient(app, client=("10.0.0.20", 50000))
        denied = TestClient(app, client=("10.0.1.30", 50000))

        def request_headers() -> dict[str, str]:
            return sign_request(
                secret="node-secret-" + "x" * 32,
                method="GET",
                target="/api/v1/status",
                body=b"",
                node_id="node-1",
                user_identity="gateway:status",
            ).headers

        allowed_response = allowed.get(
            "/api/v1/status",
            headers=request_headers(),
        )
        denied_response = denied.get(
            "/api/v1/status",
            headers=request_headers(),
        )

        self.assertEqual(allowed_response.status_code, 200)
        self.assertEqual(denied_response.status_code, 403)
        self.assertEqual(
            denied_response.json()["error"]["message"],
            "request source is not an allowed gateway",
        )


if __name__ == "__main__":
    unittest.main()
