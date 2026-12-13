"""Tests for encrypted Gateway Cookie sessions."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from gost_thread.http_api.auth import AuthPrincipal
from gost_thread.http_api.gateway_session import (
    GatewaySessionManager,
    GatewaySessionNotFound,
)
from gost_thread.http_api.gateway_store import GatewayStore
from gost_thread.http_api.oidc_bff import OIDCTokenSet
from gost_thread.http_api.settings import APIRole, APISettings


class FakeOIDCBFF:
    def __init__(self) -> None:
        self.refresh_calls: list[str] = []
        self.revoked: list[str] = []

    async def refresh(self, refresh_token: str) -> OIDCTokenSet:
        self.refresh_calls.append(refresh_token)
        return OIDCTokenSet(
            access_token="new-access-token",
            refresh_token="new-refresh-token",
            id_token="new-id-token",
            expires_at=datetime.now(UTC) + timedelta(minutes=5),
            principal=AuthPrincipal(
                issuer="https://id.example.com",
                subject="user-a",
                display_name="User A",
                roles=("viewer",),
                method="oidc",
            ),
        )

    async def revoke(self, token: str) -> None:
        self.revoked.append(token)

    async def logout_url(self, id_token: str | None) -> str:
        return f"https://id.example.com/logout?hint={id_token}"


class GatewaySessionManagerTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.store = GatewayStore(root / "gateway.sqlite3")
        self.settings = APISettings(
            config_dir=root / "config",
            project_dir=root,
            role=APIRole.GATEWAY,
            gateway_db=root / "gateway.sqlite3",
            gateway_signing_key="x" * 32,
            gateway_url="https://gateway.example",
            gateway_allowed_node_hosts=("node.example",),
            cors_origins=("https://app.example",),
            oidc_required_roles=("viewer",),
            session_encryption_key="session-key-" + "s" * 32,
            session_refresh_leeway_seconds=60,
        )
        self.bff = FakeOIDCBFF()
        self.manager = GatewaySessionManager(
            settings=self.settings,
            store=self.store,
            oidc_bff=self.bff,  # type: ignore[arg-type]
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    async def test_session_tokens_are_encrypted_and_raw_id_is_not_stored(
        self,
    ) -> None:
        raw_id, session = self.manager.create(
            OIDCTokenSet(
                access_token="plain-access-token",
                refresh_token="plain-refresh-token",
                id_token="plain-id-token",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                principal=AuthPrincipal(
                    issuer="https://id.example.com",
                    subject="user-a",
                    display_name="User A",
                    roles=("viewer",),
                    method="oidc",
                ),
            )
        )

        with self.store._connect() as connection:
            row = connection.execute(
                "SELECT * FROM gateway_sessions"
            ).fetchone()

        self.assertIsNotNone(row)
        assert row is not None
        self.assertNotEqual(row["id_hash"], raw_id)
        self.assertNotIn(
            "plain-access-token",
            row["access_token_encrypted"],
        )
        self.assertNotIn(
            "plain-refresh-token",
            row["refresh_token_encrypted"],
        )
        authenticated = await self.manager.authenticate(raw_id)
        self.assertEqual(authenticated.principal.subject, "user-a")
        self.assertEqual(
            authenticated.principal.method,
            "gateway-session",
        )
        self.assertEqual(session.record.user.subject, "user-a")

    async def test_expiring_access_token_is_refreshed(self) -> None:
        raw_id, _ = self.manager.create(
            OIDCTokenSet(
                access_token="old-access-token",
                refresh_token="old-refresh-token",
                id_token="old-id-token",
                expires_at=datetime.now(UTC) + timedelta(seconds=1),
                principal=AuthPrincipal(
                    issuer="https://id.example.com",
                    subject="user-a",
                    display_name="User A",
                    roles=("viewer",),
                    method="oidc",
                ),
            )
        )

        session = await self.manager.authenticate(raw_id)

        self.assertEqual(self.bff.refresh_calls, ["old-refresh-token"])
        self.assertEqual(session.record.refresh_generation, 1)
        self.assertEqual(
            self.manager._decrypt(
                session.record.refresh_token_encrypted
            ),
            "new-refresh-token",
        )

    async def test_logout_revokes_local_and_idp_session(self) -> None:
        raw_id, _ = self.manager.create(
            OIDCTokenSet(
                access_token="access-token",
                refresh_token="refresh-token",
                id_token="id-token",
                expires_at=datetime.now(UTC) + timedelta(minutes=5),
                principal=AuthPrincipal(
                    issuer="https://id.example.com",
                    subject="user-a",
                    display_name="User A",
                    roles=("viewer",),
                    method="oidc",
                ),
            )
        )

        logout_url = await self.manager.revoke(raw_id)

        self.assertEqual(self.bff.revoked, ["refresh-token"])
        self.assertIn("hint=id-token", logout_url or "")
        with self.assertRaises(GatewaySessionNotFound):
            await self.manager.authenticate(raw_id)

