"""SQLite persistence for the identity-aware API gateway."""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Iterator
from uuid import uuid4

from gost_thread.http_api.auth import AuthPrincipal


class GatewayStoreError(ValueError):
    """Base class for gateway registry failures."""


class InvalidEnrollmentCode(GatewayStoreError):
    """Raised when an enrollment code is invalid or already consumed."""


class NodeNotFound(GatewayStoreError):
    """Raised when a node is not registered."""


@dataclass(frozen=True, slots=True)
class UserRecord:
    id: int
    issuer: str
    subject: str
    display_name: str
    roles: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class NodeRecord:
    id: str
    owner_user_id: int
    name: str
    endpoint: str
    status: str
    created_at: str
    last_seen_at: str | None
    revoked_at: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "id": self.id,
            "name": self.name,
            "endpoint": self.endpoint,
            "status": self.status,
            "created_at": self.created_at,
            "last_seen_at": self.last_seen_at,
            "revoked_at": self.revoked_at,
        }


@dataclass(frozen=True, slots=True)
class NodeStatusSnapshot:
    node_id: str
    observed_at: str
    reachable: bool
    payload: dict[str, object]
    error: str | None

    def to_dict(self) -> dict[str, object]:
        return {
            "node_id": self.node_id,
            "observed_at": self.observed_at,
            "reachable": self.reachable,
            "payload": self.payload,
            "error": self.error,
        }


@dataclass(frozen=True, slots=True)
class OIDCLoginTransaction:
    transaction_hash: str
    state_hash: str
    nonce: str
    code_verifier_encrypted: str
    redirect_uri: str
    return_to: str | None
    created_at: str
    expires_at: str
    consumed_at: str | None


@dataclass(frozen=True, slots=True)
class GatewaySessionRecord:
    id_hash: str
    user: UserRecord
    access_token_encrypted: str
    refresh_token_encrypted: str | None
    id_token_encrypted: str | None
    access_expires_at: str
    session_expires_at: str
    idle_expires_at: str
    refresh_generation: int
    created_at: str
    last_seen_at: str
    revoked_at: str | None


_SCHEMA = """
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    issuer TEXT NOT NULL,
    subject TEXT NOT NULL,
    display_name TEXT NOT NULL,
    roles_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (issuer, subject)
);

CREATE TABLE IF NOT EXISTS nodes (
    id TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    endpoint TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL,
    last_seen_at TEXT,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS nodes_owner_idx
    ON nodes(owner_user_id, created_at);

CREATE TABLE IF NOT EXISTS enrollment_codes (
    code_hash TEXT PRIMARY KEY,
    owner_user_id INTEGER NOT NULL REFERENCES users(id),
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    used_at TEXT
);

CREATE TABLE IF NOT EXISTS audit_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_identity TEXT,
    node_id TEXT,
    action TEXT NOT NULL,
    result TEXT NOT NULL,
    request_id TEXT,
    source_ip TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS node_status_snapshots (
    node_id TEXT PRIMARY KEY REFERENCES nodes(id) ON DELETE CASCADE,
    observed_at TEXT NOT NULL,
    reachable INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    error TEXT
);

CREATE TABLE IF NOT EXISTS oidc_login_transactions (
    transaction_hash TEXT PRIMARY KEY,
    state_hash TEXT NOT NULL UNIQUE,
    nonce TEXT NOT NULL,
    code_verifier_encrypted TEXT NOT NULL,
    redirect_uri TEXT NOT NULL,
    return_to TEXT,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    consumed_at TEXT
);

CREATE INDEX IF NOT EXISTS oidc_login_transactions_expiry_idx
    ON oidc_login_transactions(expires_at);

CREATE TABLE IF NOT EXISTS gateway_sessions (
    id_hash TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    access_token_encrypted TEXT NOT NULL,
    refresh_token_encrypted TEXT,
    id_token_encrypted TEXT,
    access_expires_at TEXT NOT NULL,
    session_expires_at TEXT NOT NULL,
    idle_expires_at TEXT NOT NULL,
    refresh_generation INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL,
    revoked_at TEXT
);

CREATE INDEX IF NOT EXISTS gateway_sessions_user_idx
    ON gateway_sessions(user_id, created_at);

CREATE INDEX IF NOT EXISTS gateway_sessions_expiry_idx
    ON gateway_sessions(session_expires_at, idle_expires_at);
"""


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _timestamp(value: datetime) -> str:
    return value.isoformat()


def _code_hash(code: str) -> str:
    return hashlib.sha256(code.encode("utf-8")).hexdigest()


class GatewayStore:
    """Persist user, node, enrollment, and audit state on one gateway."""

    def __init__(self, path: str | os.PathLike[str]) -> None:
        self.path = Path(path)
        self.initialize()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(
            self.path,
            timeout=10,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 10000")
        try:
            yield connection
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as connection:
            connection.executescript(_SCHEMA)
            connection.execute("PRAGMA journal_mode = WAL")
        try:
            self.path.chmod(0o600)
        except OSError:
            pass

    def upsert_user(self, principal: AuthPrincipal) -> UserRecord:
        now = _timestamp(_utc_now())
        roles_json = json.dumps(
            sorted(set(principal.roles)),
            separators=(",", ":"),
        )
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO users (
                    issuer, subject, display_name, roles_json,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(issuer, subject) DO UPDATE SET
                    display_name = excluded.display_name,
                    roles_json = excluded.roles_json,
                    updated_at = excluded.updated_at
                """,
                (
                    principal.issuer,
                    principal.subject,
                    principal.display_name,
                    roles_json,
                    now,
                    now,
                ),
            )
            row = connection.execute(
                """
                SELECT id, issuer, subject, display_name, roles_json
                FROM users
                WHERE issuer = ? AND subject = ?
                """,
                (principal.issuer, principal.subject),
            ).fetchone()
        if row is None:
            raise GatewayStoreError("could not persist gateway user")
        return self._user_record(row)

    def ensure_bootstrap_user(self) -> UserRecord:
        """Return the non-interactive owner used by configured enrollment."""

        principal = AuthPrincipal(
            issuer="urn:gost-thread:gateway",
            subject="bootstrap",
            display_name="Gateway bootstrap",
            roles=("system",),
            method="configured-enrollment",
        )
        return self.upsert_user(principal)

    def issue_enrollment_code(
        self,
        owner_user_id: int,
        *,
        lifetime_seconds: int = 600,
    ) -> tuple[str, datetime]:
        if lifetime_seconds <= 0:
            raise ValueError("enrollment code lifetime must be positive")
        code = secrets.token_urlsafe(24)
        created = _utc_now()
        expires = created + timedelta(seconds=lifetime_seconds)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO enrollment_codes (
                    code_hash, owner_user_id, created_at, expires_at
                ) VALUES (?, ?, ?, ?)
                """,
                (
                    _code_hash(code),
                    owner_user_id,
                    _timestamp(created),
                    _timestamp(expires),
                ),
            )
        return code, expires

    def create_login_transaction(
        self,
        *,
        transaction_hash: str,
        state_hash: str,
        nonce: str,
        code_verifier_encrypted: str,
        redirect_uri: str,
        return_to: str | None,
        lifetime_seconds: int,
    ) -> datetime:
        if lifetime_seconds <= 0:
            raise ValueError("login transaction lifetime must be positive")
        created = _utc_now()
        expires = created + timedelta(seconds=lifetime_seconds)
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO oidc_login_transactions (
                    transaction_hash, state_hash, nonce,
                    code_verifier_encrypted, redirect_uri, return_to,
                    created_at, expires_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    transaction_hash,
                    state_hash,
                    nonce,
                    code_verifier_encrypted,
                    redirect_uri,
                    return_to,
                    _timestamp(created),
                    _timestamp(expires),
                ),
            )
        return expires

    def consume_login_transaction(
        self,
        *,
        transaction_hash: str,
        state_hash: str,
    ) -> OIDCLoginTransaction:
        now = _utc_now()
        now_text = _timestamp(now)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT transaction_hash, state_hash, nonce,
                       code_verifier_encrypted, redirect_uri, return_to,
                       created_at, expires_at, consumed_at
                FROM oidc_login_transactions
                WHERE transaction_hash = ?
                """,
                (transaction_hash,),
            ).fetchone()
            if row is None:
                raise GatewayStoreError("login transaction does not exist")
            if not secrets.compare_digest(str(row["state_hash"]), state_hash):
                raise GatewayStoreError("OIDC state does not match")
            if row["consumed_at"] is not None:
                raise GatewayStoreError("login transaction was already used")
            if datetime.fromisoformat(str(row["expires_at"])) <= now:
                raise GatewayStoreError("login transaction has expired")
            connection.execute(
                """
                UPDATE oidc_login_transactions
                SET consumed_at = ?
                WHERE transaction_hash = ? AND consumed_at IS NULL
                """,
                (now_text, transaction_hash),
            )
        return self._login_transaction_record(row)

    def create_session(
        self,
        *,
        id_hash: str,
        user_id: int,
        access_token_encrypted: str,
        refresh_token_encrypted: str | None,
        id_token_encrypted: str | None,
        access_expires_at: str,
        session_expires_at: str,
        idle_expires_at: str,
    ) -> GatewaySessionRecord:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO gateway_sessions (
                    id_hash, user_id, access_token_encrypted,
                    refresh_token_encrypted, id_token_encrypted,
                    access_expires_at, session_expires_at,
                    idle_expires_at, refresh_generation,
                    created_at, last_seen_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (
                    id_hash,
                    user_id,
                    access_token_encrypted,
                    refresh_token_encrypted,
                    id_token_encrypted,
                    access_expires_at,
                    session_expires_at,
                    idle_expires_at,
                    now,
                    now,
                ),
            )
        return self.get_session(id_hash)

    def get_session(self, id_hash: str) -> GatewaySessionRecord:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT s.id_hash, s.user_id,
                       u.id AS id,
                       s.access_token_encrypted,
                       s.refresh_token_encrypted,
                       s.id_token_encrypted,
                       s.access_expires_at,
                       s.session_expires_at,
                       s.idle_expires_at,
                       s.refresh_generation,
                       s.created_at, s.last_seen_at, s.revoked_at,
                       u.issuer, u.subject, u.display_name, u.roles_json
                FROM gateway_sessions AS s
                JOIN users AS u ON u.id = s.user_id
                WHERE s.id_hash = ?
                """,
                (id_hash,),
            ).fetchone()
        if row is None:
            raise GatewayStoreError("gateway session does not exist")
        user = self._user_record(row)
        return GatewaySessionRecord(
            id_hash=str(row["id_hash"]),
            user=user,
            access_token_encrypted=str(row["access_token_encrypted"]),
            refresh_token_encrypted=(
                str(row["refresh_token_encrypted"])
                if row["refresh_token_encrypted"] is not None
                else None
            ),
            id_token_encrypted=(
                str(row["id_token_encrypted"])
                if row["id_token_encrypted"] is not None
                else None
            ),
            access_expires_at=str(row["access_expires_at"]),
            session_expires_at=str(row["session_expires_at"]),
            idle_expires_at=str(row["idle_expires_at"]),
            refresh_generation=int(row["refresh_generation"]),
            created_at=str(row["created_at"]),
            last_seen_at=str(row["last_seen_at"]),
            revoked_at=(
                str(row["revoked_at"])
                if row["revoked_at"] is not None
                else None
            ),
        )

    def update_session_tokens(
        self,
        *,
        id_hash: str,
        expected_generation: int,
        access_token_encrypted: str,
        refresh_token_encrypted: str | None,
        id_token_encrypted: str | None,
        access_expires_at: str,
        idle_expires_at: str,
    ) -> bool:
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE gateway_sessions
                SET access_token_encrypted = ?,
                    refresh_token_encrypted = ?,
                    id_token_encrypted = ?,
                    access_expires_at = ?,
                    idle_expires_at = ?,
                    last_seen_at = ?,
                    refresh_generation = refresh_generation + 1
                WHERE id_hash = ?
                  AND refresh_generation = ?
                  AND revoked_at IS NULL
                """,
                (
                    access_token_encrypted,
                    refresh_token_encrypted,
                    id_token_encrypted,
                    access_expires_at,
                    idle_expires_at,
                    _timestamp(_utc_now()),
                    id_hash,
                    expected_generation,
                ),
            ).rowcount
        return bool(updated)

    def touch_session(
        self,
        id_hash: str,
        *,
        idle_expires_at: str,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE gateway_sessions
                SET last_seen_at = ?, idle_expires_at = ?
                WHERE id_hash = ? AND revoked_at IS NULL
                """,
                (_timestamp(_utc_now()), idle_expires_at, id_hash),
            )

    def revoke_session(self, id_hash: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE gateway_sessions
                SET revoked_at = COALESCE(revoked_at, ?)
                WHERE id_hash = ?
                """,
                (_timestamp(_utc_now()), id_hash),
            )

    def revoke_user_sessions(self, user_id: int) -> int:
        with self._connect() as connection:
            return connection.execute(
                """
                UPDATE gateway_sessions
                SET revoked_at = ?
                WHERE user_id = ? AND revoked_at IS NULL
                """,
                (_timestamp(_utc_now()), user_id),
            ).rowcount

    def cleanup_expired_gateway_state(self) -> None:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute(
                """
                DELETE FROM oidc_login_transactions
                WHERE expires_at <= ?
                """,
                (now,),
            )
            connection.execute(
                """
                DELETE FROM gateway_sessions
                WHERE session_expires_at <= ?
                   OR idle_expires_at <= ?
                   OR revoked_at IS NOT NULL
                """,
                (now, now),
            )

    def consume_enrollment_code(
        self,
        code: str,
        *,
        name: str,
        endpoint: str,
    ) -> tuple[NodeRecord, int]:
        now = _utc_now()
        now_text = _timestamp(now)
        code_digest = _code_hash(code)
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            row = connection.execute(
                """
                SELECT owner_user_id, expires_at, used_at
                FROM enrollment_codes
                WHERE code_hash = ?
                """,
                (code_digest,),
            ).fetchone()
            if row is None or row["used_at"] is not None:
                raise InvalidEnrollmentCode(
                    "enrollment code is invalid or already used"
                )
            if datetime.fromisoformat(row["expires_at"]) <= now:
                raise InvalidEnrollmentCode("enrollment code has expired")
            owner_user_id = int(row["owner_user_id"])
            node_id = uuid4().hex
            connection.execute(
                """
                UPDATE enrollment_codes
                SET used_at = ?
                WHERE code_hash = ?
                """,
                (now_text, code_digest),
            )
            connection.execute(
                """
                INSERT INTO nodes (
                    id, owner_user_id, name, endpoint, status, created_at
                ) VALUES (?, ?, ?, ?, 'active', ?)
                """,
                (
                    node_id,
                    owner_user_id,
                    name,
                    endpoint,
                    now_text,
                ),
            )
            node_row = connection.execute(
                """
                SELECT id, owner_user_id, name, endpoint, status,
                       created_at, last_seen_at, revoked_at
                FROM nodes
                WHERE id = ?
                """,
                (node_id,),
            ).fetchone()
        if node_row is None:
            raise GatewayStoreError("could not create gateway node")
        return self._node_record(node_row), owner_user_id

    def enroll_with_shared_key(
        self,
        *,
        name: str,
        endpoint: str,
    ) -> tuple[NodeRecord, int]:
        """Create or refresh a node enrolled with the configured shared key."""

        owner = self.ensure_bootstrap_user()
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            connection.execute("BEGIN IMMEDIATE")
            owner_rows = connection.execute(
                """
                SELECT id, owner_user_id, name, endpoint, status,
                       created_at, last_seen_at, revoked_at
                FROM nodes
                WHERE owner_user_id = ? AND name = ? AND status = 'active'
                  AND revoked_at IS NULL
                ORDER BY created_at, id
                LIMIT 1
                """,
                (owner.id, name),
            )
            row = owner_rows.fetchone()
            if row is None:
                row = connection.execute(
                    """
                    SELECT id, owner_user_id, name, endpoint, status,
                           created_at, last_seen_at, revoked_at
                    FROM nodes
                    WHERE endpoint = ? AND status = 'active'
                      AND revoked_at IS NULL
                    ORDER BY created_at, id
                    LIMIT 1
                    """,
                    (endpoint,),
                ).fetchone()
            if row is None:
                node_id = uuid4().hex
                connection.execute(
                    """
                    INSERT INTO nodes (
                        id, owner_user_id, name, endpoint, status,
                        created_at, last_seen_at
                    ) VALUES (?, ?, ?, ?, 'active', ?, ?)
                    """,
                    (
                        node_id,
                        owner.id,
                        name,
                        endpoint,
                        now,
                        now,
                    ),
                )
                row = connection.execute(
                    """
                    SELECT id, owner_user_id, name, endpoint, status,
                           created_at, last_seen_at, revoked_at
                    FROM nodes
                    WHERE id = ?
                    """,
                    (node_id,),
                ).fetchone()
            else:
                connection.execute(
                    """
                    UPDATE nodes
                    SET endpoint = ?, name = ?, last_seen_at = ?
                    WHERE id = ?
                    """,
                    (endpoint, name, now, row["id"]),
                )
                row = connection.execute(
                    """
                    SELECT id, owner_user_id, name, endpoint, status,
                           created_at, last_seen_at, revoked_at
                    FROM nodes
                    WHERE id = ?
                    """,
                    (row["id"],),
                ).fetchone()
        if row is None:
            raise GatewayStoreError("could not create gateway node")
        return self._node_record(row), owner.id

    def store_node_status(
        self,
        node_id: str,
        *,
        observed_at: str,
        reachable: bool,
        payload: dict[str, object] | None = None,
        error: str | None = None,
    ) -> NodeStatusSnapshot:
        selected_payload = payload or {}
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO node_status_snapshots (
                    node_id, observed_at, reachable, payload_json, error
                ) VALUES (?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    observed_at = excluded.observed_at,
                    reachable = excluded.reachable,
                    payload_json = excluded.payload_json,
                    error = excluded.error
                """,
                (
                    node_id,
                    observed_at,
                    1 if reachable else 0,
                    json.dumps(
                        selected_payload,
                        ensure_ascii=False,
                        separators=(",", ":"),
                    ),
                    error,
                ),
            )
        return NodeStatusSnapshot(
            node_id=node_id,
            observed_at=observed_at,
            reachable=reachable,
            payload=selected_payload,
            error=error,
        )

    def get_node_status(
        self,
        node_id: str,
    ) -> NodeStatusSnapshot | None:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT node_id, observed_at, reachable, payload_json, error
                FROM node_status_snapshots
                WHERE node_id = ?
                """,
                (node_id,),
            ).fetchone()
        return None if row is None else self._status_record(row)

    def list_node_statuses(self) -> tuple[NodeStatusSnapshot, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT node_id, observed_at, reachable, payload_json, error
                FROM node_status_snapshots
                ORDER BY node_id
                """
            ).fetchall()
        return tuple(self._status_record(row) for row in rows)

    def list_nodes(self) -> tuple[NodeRecord, ...]:
        with self._connect() as connection:
            rows = connection.execute(
                """
                SELECT id, owner_user_id, name, endpoint, status,
                       created_at, last_seen_at, revoked_at
                FROM nodes
                ORDER BY created_at, id
                """
            ).fetchall()
        return tuple(self._node_record(row) for row in rows)

    def get_node(self, node_id: str) -> NodeRecord:
        with self._connect() as connection:
            row = connection.execute(
                """
                SELECT id, owner_user_id, name, endpoint, status,
                       created_at, last_seen_at, revoked_at
                FROM nodes
                WHERE id = ?
                """,
                (node_id,),
            ).fetchone()
        if row is None:
            raise NodeNotFound("node does not exist")
        return self._node_record(row)

    def touch_node(self, node_id: str) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                UPDATE nodes
                SET last_seen_at = ?
                WHERE id = ?
                """,
                (_timestamp(_utc_now()), node_id),
            )

    def revoke_node(self, node_id: str) -> NodeRecord:
        now = _timestamp(_utc_now())
        with self._connect() as connection:
            updated = connection.execute(
                """
                UPDATE nodes
                SET status = 'revoked', revoked_at = ?
                WHERE id = ?
                """,
                (now, node_id),
            ).rowcount
        if not updated:
            raise NodeNotFound("node does not exist")
        return self.get_node(node_id)

    def record_audit(
        self,
        *,
        actor_identity: str | None,
        node_id: str | None,
        action: str,
        result: str,
        request_id: str | None,
        source_ip: str | None,
    ) -> None:
        with self._connect() as connection:
            connection.execute(
                """
                INSERT INTO audit_events (
                    actor_identity, node_id, action, result,
                    request_id, source_ip, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    actor_identity,
                    node_id,
                    action,
                    result,
                    request_id,
                    source_ip,
                    _timestamp(_utc_now()),
                ),
            )

    @staticmethod
    def _user_record(row: sqlite3.Row) -> UserRecord:
        roles = json.loads(row["roles_json"])
        return UserRecord(
            id=int(row["id"]),
            issuer=str(row["issuer"]),
            subject=str(row["subject"]),
            display_name=str(row["display_name"]),
            roles=tuple(str(role) for role in roles),
        )

    @staticmethod
    def _node_record(row: sqlite3.Row) -> NodeRecord:
        return NodeRecord(
            id=str(row["id"]),
            owner_user_id=int(row["owner_user_id"]),
            name=str(row["name"]),
            endpoint=str(row["endpoint"]),
            status=str(row["status"]),
            created_at=str(row["created_at"]),
            last_seen_at=(
                str(row["last_seen_at"])
                if row["last_seen_at"] is not None
                else None
            ),
            revoked_at=(
                str(row["revoked_at"])
                if row["revoked_at"] is not None
                else None
            ),
        )

    @staticmethod
    def _status_record(row: sqlite3.Row) -> NodeStatusSnapshot:
        payload = json.loads(row["payload_json"])
        if not isinstance(payload, dict):
            payload = {}
        return NodeStatusSnapshot(
            node_id=str(row["node_id"]),
            observed_at=str(row["observed_at"]),
            reachable=bool(row["reachable"]),
            payload=payload,
            error=(
                str(row["error"])
                if row["error"] is not None
                else None
            ),
        )

    @staticmethod
    def _login_transaction_record(
        row: sqlite3.Row,
    ) -> OIDCLoginTransaction:
        return OIDCLoginTransaction(
            transaction_hash=str(row["transaction_hash"]),
            state_hash=str(row["state_hash"]),
            nonce=str(row["nonce"]),
            code_verifier_encrypted=str(
                row["code_verifier_encrypted"]
            ),
            redirect_uri=str(row["redirect_uri"]),
            return_to=(
                str(row["return_to"])
                if row["return_to"] is not None
                else None
            ),
            created_at=str(row["created_at"]),
            expires_at=str(row["expires_at"]),
            consumed_at=(
                str(row["consumed_at"])
                if row["consumed_at"] is not None
                else None
            ),
        )
