"""Encrypted Gateway session management backed by SQLite."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM

from gost_thread.http_api.auth import AuthPrincipal
from gost_thread.http_api.gateway_store import (
    GatewaySessionRecord,
    GatewayStore,
    GatewayStoreError,
)
from gost_thread.http_api.oidc_bff import (
    OIDCBFFClient,
    OIDCBFFError,
    OIDCTokenSet,
)
from gost_thread.http_api.settings import APISettings


class GatewaySessionError(ValueError):
    """Base error for Gateway Cookie sessions."""


class GatewaySessionNotFound(GatewaySessionError):
    """Raised when a session is missing, expired, or revoked."""


class GatewaySessionForbidden(GatewaySessionError):
    """Raised when the current OIDC identity is no longer authorized."""


@dataclass(frozen=True, slots=True)
class ActiveGatewaySession:
    raw_id: str
    record: GatewaySessionRecord

    @property
    def principal(self) -> AuthPrincipal:
        user = self.record.user
        return AuthPrincipal(
            issuer=user.issuer,
            subject=user.subject,
            display_name=user.display_name,
            roles=user.roles,
            method="gateway-session",
        )


@dataclass(frozen=True, slots=True)
class StartedGatewayLogin:
    transaction_id: str
    state: str
    authorization_url: str


@dataclass(frozen=True, slots=True)
class ConsumedGatewayLogin:
    nonce: str
    code_verifier: str
    redirect_uri: str
    return_to: str | None


def _timestamp(value: datetime) -> str:
    return value.astimezone(UTC).isoformat()


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=UTC)
    return parsed.astimezone(UTC)


class GatewaySessionManager:
    """Create, authenticate, refresh, and revoke browser sessions."""

    def __init__(
        self,
        *,
        settings: APISettings,
        store: GatewayStore,
        oidc_bff: OIDCBFFClient,
    ) -> None:
        if settings.session_encryption_key is None:
            raise ValueError("session encryption key is required")
        if len(settings.session_encryption_key.encode("utf-8")) < 32:
            raise ValueError(
                "session encryption key must contain at least 32 bytes"
            )
        self.settings = settings
        self.store = store
        self.oidc_bff = oidc_bff
        self._cipher = AESGCM(
            hashlib.sha256(
                settings.session_encryption_key.encode("utf-8")
            ).digest()
        )
        self._refresh_lock = asyncio.Lock()

    @staticmethod
    def _hash_id(value: str) -> str:
        return hashlib.sha256(value.encode("utf-8")).hexdigest()

    def _encrypt(self, value: str | None) -> str | None:
        if value is None:
            return None
        nonce = secrets.token_bytes(12)
        ciphertext = self._cipher.encrypt(
            nonce,
            value.encode("utf-8"),
            None,
        )
        return base64.urlsafe_b64encode(nonce + ciphertext).decode("ascii")

    def _decrypt(self, value: str | None) -> str | None:
        if value is None:
            return None
        try:
            encoded = base64.urlsafe_b64decode(value.encode("ascii"))
            plaintext = self._cipher.decrypt(
                encoded[:12],
                encoded[12:],
                None,
            )
            return plaintext.decode("utf-8")
        except (InvalidTag, ValueError, UnicodeDecodeError) as exc:
            raise GatewaySessionError(
                "gateway session token cannot be decrypted"
            ) from exc

    def create(self, token_set: OIDCTokenSet) -> tuple[str, ActiveGatewaySession]:
        self._require_allowed_roles(token_set.principal)
        user = self.store.upsert_user(token_set.principal)
        raw_id = secrets.token_urlsafe(32)
        now = datetime.now(UTC)
        record = self.store.create_session(
            id_hash=self._hash_id(raw_id),
            user_id=user.id,
            access_token_encrypted=self._encrypt(token_set.access_token) or "",
            refresh_token_encrypted=self._encrypt(
                token_set.refresh_token
            ),
            id_token_encrypted=self._encrypt(token_set.id_token),
            access_expires_at=_timestamp(token_set.expires_at),
            session_expires_at=_timestamp(
                now + timedelta(seconds=self.settings.session_ttl_seconds)
            ),
            idle_expires_at=_timestamp(
                now
                + timedelta(seconds=self.settings.session_idle_ttl_seconds)
            ),
        )
        return raw_id, ActiveGatewaySession(raw_id=raw_id, record=record)

    async def begin_login(
        self,
        *,
        return_to: str | None,
    ) -> StartedGatewayLogin:
        login = await self.oidc_bff.begin_login(return_to=return_to)
        self.store.create_login_transaction(
            transaction_hash=self._hash_id(login.transaction_id),
            state_hash=self._hash_id(login.state),
            nonce=login.nonce,
            code_verifier_encrypted=(
                self._encrypt(login.code_verifier) or ""
            ),
            redirect_uri=self.settings.oidc_redirect_uri or "",
            return_to=return_to,
            lifetime_seconds=600,
        )
        return StartedGatewayLogin(
            transaction_id=login.transaction_id,
            state=login.state,
            authorization_url=login.authorization_url,
        )

    def consume_login(
        self,
        *,
        transaction_id: str,
        state: str,
    ) -> ConsumedGatewayLogin:
        try:
            record = self.store.consume_login_transaction(
                transaction_hash=self._hash_id(transaction_id),
                state_hash=self._hash_id(state),
            )
        except GatewayStoreError as exc:
            raise GatewaySessionError(str(exc)) from exc
        code_verifier = self._decrypt(
            record.code_verifier_encrypted
        )
        if code_verifier is None:
            raise GatewaySessionError(
                "OIDC login transaction has no PKCE verifier"
            )
        return ConsumedGatewayLogin(
            nonce=record.nonce,
            code_verifier=code_verifier,
            redirect_uri=record.redirect_uri,
            return_to=record.return_to,
        )

    async def authenticate(
        self,
        raw_id: str,
    ) -> ActiveGatewaySession:
        record = self._load_usable(raw_id)
        now = datetime.now(UTC)
        access_expires = _parse_timestamp(record.access_expires_at)
        if access_expires <= now + timedelta(
            seconds=self.settings.session_refresh_leeway_seconds
        ):
            record = await self._refresh_record(record)
        self._touch(record, now=now)
        return ActiveGatewaySession(raw_id=raw_id, record=record)

    async def load(self, raw_id: str) -> ActiveGatewaySession:
        """Load and touch a session without triggering an implicit refresh."""

        record = self._load_usable(raw_id)
        self._touch(record, now=datetime.now(UTC))
        return ActiveGatewaySession(raw_id=raw_id, record=record)

    async def refresh(self, raw_id: str) -> ActiveGatewaySession:
        record = self._load_usable(raw_id)
        record = await self._refresh_record(record)
        self._touch(record, now=datetime.now(UTC))
        return ActiveGatewaySession(raw_id=raw_id, record=record)

    async def revoke(self, raw_id: str) -> str | None:
        id_hash = self._hash_id(raw_id)
        try:
            record = self.store.get_session(id_hash)
        except GatewayStoreError:
            return None
        logout_url: str | None = None
        id_token = self._decrypt(record.id_token_encrypted)
        refresh_token = self._decrypt(record.refresh_token_encrypted)
        self.store.revoke_session(id_hash)
        if refresh_token is not None:
            try:
                await self.oidc_bff.revoke(refresh_token)
            except OIDCBFFError:
                pass
        try:
            logout_url = await self.oidc_bff.logout_url(id_token)
        except OIDCBFFError:
            pass
        return logout_url

    def revoke_all_for_user(self, user_id: int) -> int:
        return self.store.revoke_user_sessions(user_id)

    def _load_usable(self, raw_id: str) -> GatewaySessionRecord:
        try:
            record = self.store.get_session(self._hash_id(raw_id))
        except GatewayStoreError as exc:
            raise GatewaySessionNotFound(
                "gateway session does not exist"
            ) from exc
        now = datetime.now(UTC)
        if (
            record.revoked_at is not None
            or _parse_timestamp(record.session_expires_at) <= now
            or _parse_timestamp(record.idle_expires_at) <= now
        ):
            self.store.revoke_session(record.id_hash)
            raise GatewaySessionNotFound(
                "gateway session is expired or revoked"
            )
        return record

    async def _refresh_record(
        self,
        record: GatewaySessionRecord,
    ) -> GatewaySessionRecord:
        async with self._refresh_lock:
            current = self._load_usable_from_record(record)
            refresh_token = self._decrypt(
                current.refresh_token_encrypted
            )
            if refresh_token is None:
                self.store.revoke_session(current.id_hash)
                raise GatewaySessionNotFound(
                    "gateway session has no refresh token"
                )
            try:
                token_set = await self.oidc_bff.refresh(refresh_token)
            except OIDCBFFError as exc:
                self.store.revoke_session(current.id_hash)
                raise GatewaySessionNotFound(
                    "gateway session refresh failed"
                ) from exc
            try:
                self._require_allowed_roles(token_set.principal)
            except GatewaySessionForbidden:
                self.store.revoke_session(current.id_hash)
                raise
            user = self.store.upsert_user(token_set.principal)
            if user.id != current.user.id:
                self.store.revoke_session(current.id_hash)
                raise GatewaySessionNotFound(
                    "gateway session identity changed during refresh"
                )
            refresh_token_encrypted = self._encrypt(
                token_set.refresh_token
            )
            if refresh_token_encrypted is None:
                refresh_token_encrypted = current.refresh_token_encrypted
            id_token_encrypted = self._encrypt(token_set.id_token)
            if id_token_encrypted is None:
                id_token_encrypted = current.id_token_encrypted
            now = datetime.now(UTC)
            idle_expires_at = min(
                now
                + timedelta(seconds=self.settings.session_idle_ttl_seconds),
                _parse_timestamp(current.session_expires_at),
            )
            updated = self.store.update_session_tokens(
                id_hash=current.id_hash,
                expected_generation=current.refresh_generation,
                access_token_encrypted=(
                    self._encrypt(token_set.access_token) or ""
                ),
                refresh_token_encrypted=refresh_token_encrypted,
                id_token_encrypted=id_token_encrypted,
                access_expires_at=_timestamp(token_set.expires_at),
                idle_expires_at=_timestamp(idle_expires_at),
            )
            if not updated:
                return self._load_usable_from_record(current)
            return self.store.get_session(current.id_hash)

    def _load_usable_from_record(
        self,
        record: GatewaySessionRecord,
    ) -> GatewaySessionRecord:
        current = self.store.get_session(record.id_hash)
        now = datetime.now(UTC)
        if (
            current.revoked_at is not None
            or _parse_timestamp(current.session_expires_at) <= now
            or _parse_timestamp(current.idle_expires_at) <= now
        ):
            self.store.revoke_session(current.id_hash)
            raise GatewaySessionNotFound(
                "gateway session is expired or revoked"
            )
        return current

    def _touch(
        self,
        record: GatewaySessionRecord,
        *,
        now: datetime,
    ) -> None:
        idle_expires_at = min(
            now + timedelta(seconds=self.settings.session_idle_ttl_seconds),
            _parse_timestamp(record.session_expires_at),
        )
        self.store.touch_session(
            record.id_hash,
            idle_expires_at=_timestamp(idle_expires_at),
        )

    def _require_allowed_roles(self, principal: AuthPrincipal) -> None:
        required_roles = self.settings.oidc_required_roles
        if required_roles and not any(
            role in principal.roles for role in required_roles
        ):
            raise GatewaySessionForbidden(
                "OIDC identity requires one of roles: "
                + ", ".join(required_roles)
            )
