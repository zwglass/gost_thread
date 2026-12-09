"""HMAC request signing shared by the gateway, nodes, and miner clients."""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import threading
import time
from collections.abc import Mapping
from dataclasses import dataclass

NODE_ID_HEADER = "X-GOST-Gateway-Node"
TIMESTAMP_HEADER = "X-GOST-Gateway-Timestamp"
NONCE_HEADER = "X-GOST-Gateway-Nonce"
USER_HEADER = "X-GOST-Gateway-User"
SIGNATURE_HEADER = "X-GOST-Gateway-Signature"

SIGNATURE_HEADERS = (
    NODE_ID_HEADER,
    TIMESTAMP_HEADER,
    NONCE_HEADER,
    USER_HEADER,
    SIGNATURE_HEADER,
)


class SignatureError(ValueError):
    """Raised when a gateway-signed request is invalid."""


@dataclass(frozen=True, slots=True)
class SignedRequest:
    headers: Mapping[str, str]
    timestamp: int
    nonce: str
    user_identity: str


def derive_node_signing_key(master_key: str, node_id: str) -> str:
    """Derive one stable node secret from the gateway master secret."""

    if not master_key:
        raise ValueError("gateway signing key is required")
    digest = hmac.new(
        master_key.encode("utf-8"),
        node_id.encode("utf-8"),
        hashlib.sha256,
    ).digest()
    return base64.urlsafe_b64encode(digest).decode("ascii")


def body_digest(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()


def canonical_request(
    *,
    timestamp: str,
    nonce: str,
    method: str,
    target: str,
    body: bytes,
    node_id: str,
    user_identity: str,
) -> bytes:
    values = (
        timestamp,
        nonce,
        method.upper(),
        target,
        body_digest(body),
        node_id,
        user_identity,
    )
    return "\n".join(values).encode("utf-8")


def sign_request(
    *,
    secret: str,
    method: str,
    target: str,
    body: bytes,
    node_id: str,
    user_identity: str,
) -> SignedRequest:
    timestamp = int(time.time())
    timestamp_text = str(timestamp)
    nonce = secrets.token_urlsafe(18)
    message = canonical_request(
        timestamp=timestamp_text,
        nonce=nonce,
        method=method,
        target=target,
        body=body,
        node_id=node_id,
        user_identity=user_identity,
    )
    signature = base64.urlsafe_b64encode(
        hmac.new(
            secret.encode("utf-8"),
            message,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    return SignedRequest(
        headers={
            NODE_ID_HEADER: node_id,
            TIMESTAMP_HEADER: timestamp_text,
            NONCE_HEADER: nonce,
            USER_HEADER: user_identity,
            SIGNATURE_HEADER: signature,
        },
        timestamp=timestamp,
        nonce=nonce,
        user_identity=user_identity,
    )


class ReplayCache:
    """Bound in-memory nonce history for one API process."""

    def __init__(self, max_entries: int = 10_000) -> None:
        self.max_entries = max_entries
        self._entries: dict[str, float] = {}
        self._lock = threading.Lock()

    def consume(self, nonce: str, expires_at: float) -> None:
        now = time.time()
        with self._lock:
            self._prune(now)
            if nonce in self._entries:
                raise SignatureError("gateway request nonce was already used")
            if len(self._entries) >= self.max_entries:
                oldest = min(self._entries, key=self._entries.get)
                self._entries.pop(oldest, None)
            self._entries[nonce] = expires_at

    def _prune(self, now: float) -> None:
        expired = [
            nonce
            for nonce, expires_at in self._entries.items()
            if expires_at <= now
        ]
        for nonce in expired:
            self._entries.pop(nonce, None)


def verify_signed_request(
    *,
    headers: Mapping[str, str],
    method: str,
    target: str,
    body: bytes,
    secret: str,
    expected_node_id: str,
    max_age: float,
    replay_cache: ReplayCache,
) -> str:
    node_id = headers.get(NODE_ID_HEADER, "")
    timestamp_text = headers.get(TIMESTAMP_HEADER, "")
    nonce = headers.get(NONCE_HEADER, "")
    user_identity = headers.get(USER_HEADER, "")
    supplied_signature = headers.get(SIGNATURE_HEADER, "")
    if not all(
        (
            node_id,
            timestamp_text,
            nonce,
            user_identity,
            supplied_signature,
        )
    ):
        raise SignatureError("gateway signature headers are incomplete")
    if not hmac.compare_digest(node_id, expected_node_id):
        raise SignatureError("gateway signed the wrong node ID")
    try:
        timestamp = int(timestamp_text)
    except ValueError as exc:
        raise SignatureError("gateway timestamp is invalid") from exc
    now = time.time()
    if abs(now - timestamp) > max_age:
        raise SignatureError("gateway request timestamp is outside the window")
    message = canonical_request(
        timestamp=timestamp_text,
        nonce=nonce,
        method=method,
        target=target,
        body=body,
        node_id=node_id,
        user_identity=user_identity,
    )
    expected_signature = base64.urlsafe_b64encode(
        hmac.new(
            secret.encode("utf-8"),
            message,
            hashlib.sha256,
        ).digest()
    ).decode("ascii")
    if not hmac.compare_digest(supplied_signature, expected_signature):
        raise SignatureError("gateway request signature is invalid")
    replay_cache.consume(nonce, now + max_age * 2)
    return user_identity


__all__ = [
    "NODE_ID_HEADER",
    "NONCE_HEADER",
    "ReplayCache",
    "SIGNATURE_HEADER",
    "SIGNATURE_HEADERS",
    "SignatureError",
    "SignedRequest",
    "TIMESTAMP_HEADER",
    "USER_HEADER",
    "body_digest",
    "canonical_request",
    "derive_node_signing_key",
    "sign_request",
    "verify_signed_request",
]
