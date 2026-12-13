"""Identity verification shared by HTTP API roles."""

from __future__ import annotations

import logging
import ssl
from dataclasses import dataclass
from typing import Any, Protocol

import httpx
import jwt
from jwt import PyJWKClient

logger = logging.getLogger(__name__)

_ALLOWED_ASYMMETRIC_ALGORITHMS = frozenset(
    {
        "EdDSA",
        "ES256",
        "ES384",
        "ES512",
        "PS256",
        "PS384",
        "PS512",
        "RS256",
        "RS384",
        "RS512",
    }
)


class AuthenticationError(ValueError):
    """Raised when a caller identity cannot be authenticated."""


@dataclass(frozen=True, slots=True)
class AuthPrincipal:
    """Verified caller identity used for gateway authorization."""

    issuer: str
    subject: str
    display_name: str
    roles: tuple[str, ...]
    method: str

    @property
    def identity(self) -> str:
        return f"{self.issuer}|{self.subject}"


class IdentityVerifier(Protocol):
    """Verifier interface used to keep route tests independent of an IdP."""

    def verify(self, token: str) -> AuthPrincipal:
        """Verify one bearer token and return its principal."""


class OIDCVerifier:
    """Validate OIDC access tokens through the issuer's published JWKS."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        jwks_url: str | None = None,
        ca_bundle: str | None = None,
        algorithms: tuple[str, ...] = ("RS256",),
        roles_claim: str = "groups",
        authorized_party: str | None = None,
        leeway: float = 10.0,
    ) -> None:
        if not issuer:
            raise ValueError("OIDC issuer is required")
        if not audience:
            raise ValueError("OIDC audience is required")
        if not algorithms:
            raise ValueError("at least one OIDC signing algorithm is required")
        selected_roles_claim = roles_claim.strip()
        if not selected_roles_claim:
            raise ValueError("OIDC roles claim is required")
        selected_authorized_party = (
            authorized_party.strip()
            if authorized_party is not None
            else ""
        ) or None
        unsupported = sorted(
            set(algorithms) - _ALLOWED_ASYMMETRIC_ALGORITHMS
        )
        if unsupported:
            raise ValueError(
                "OIDC algorithms must be asymmetric: "
                + ", ".join(unsupported)
            )
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self._jwks_url = jwks_url
        self._ssl_context = (
            ssl.create_default_context(cafile=ca_bundle)
            if ca_bundle is not None
            else None
        )
        self.algorithms = algorithms
        self.roles_claim = selected_roles_claim
        self.authorized_party = selected_authorized_party
        self.leeway = leeway
        self._jwks_client: PyJWKClient | None = None

    def verify(self, token: str) -> AuthPrincipal:
        try:
            signing_key = self._client().get_signing_key_from_jwt(token)
            claims = jwt.decode(
                token,
                signing_key.key,
                algorithms=list(self.algorithms),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={
                    "require": ["exp", "iat", "iss", "aud", "sub"],
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_iat": True,
                    "verify_nbf": True,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except (jwt.PyJWTError, httpx.HTTPError, ValueError) as exc:
            raise AuthenticationError("invalid or expired OIDC token") from exc

        subject = claims.get("sub")
        issuer = claims.get("iss")
        if not isinstance(subject, str) or not subject:
            raise AuthenticationError("OIDC token has no subject")
        if issuer != self.issuer:
            raise AuthenticationError("OIDC token issuer does not match")
        if (
            self.authorized_party is not None
            and claims.get("azp") != self.authorized_party
        ):
            raise AuthenticationError(
                "OIDC token was issued to an unexpected client"
            )
        roles = self._roles(
            self._claim_value(claims, self.roles_claim)
        )
        display_name = self._display_name(claims, subject)
        return AuthPrincipal(
            issuer=self.issuer,
            subject=subject,
            display_name=display_name,
            roles=roles,
            method="oidc",
        )

    def _client(self) -> PyJWKClient:
        if self._jwks_client is None:
            self._jwks_client = PyJWKClient(
                self._resolve_jwks_url(),
                cache_keys=True,
                cache_jwk_set=True,
                lifespan=300,
                timeout=10,
                ssl_context=self._ssl_context,
            )
        return self._jwks_client

    def _resolve_jwks_url(self) -> str:
        if self._jwks_url is not None:
            return self._jwks_url
        discovery_url = (
            f"{self.issuer}/.well-known/openid-configuration"
        )
        try:
            response = httpx.get(
                discovery_url,
                timeout=10,
                verify=self._ssl_context or True,
            )
            response.raise_for_status()
            document = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            logger.warning(
                "OIDC discovery request failed for %s: %s",
                discovery_url,
                exc,
            )
            raise AuthenticationError(
                "could not load OIDC discovery document"
            ) from exc
        jwks_uri = document.get("jwks_uri")
        if not isinstance(jwks_uri, str) or not jwks_uri:
            raise AuthenticationError(
                "OIDC discovery document has no jwks_uri"
            )
        self._jwks_url = jwks_uri
        return jwks_uri

    @staticmethod
    def _claim_value(claims: dict[str, Any], path: str) -> Any:
        value: Any = claims
        for segment in path.split("."):
            if not segment or not isinstance(value, dict):
                return None
            value = value.get(segment)
        return value

    def _roles(self, value: Any) -> tuple[str, ...]:
        if isinstance(value, str):
            candidates = value.split()
        elif isinstance(value, list):
            candidates = value
        else:
            return ()
        return tuple(
            dict.fromkeys(
                item.strip()
                for item in candidates
                if isinstance(item, str) and item.strip()
            )
        )

    @staticmethod
    def _display_name(claims: dict[str, Any], subject: str) -> str:
        for key in ("name", "preferred_username", "email"):
            value = claims.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return subject
