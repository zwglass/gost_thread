"""Server-side OIDC authorization-code flow for Gateway sessions."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import secrets
import ssl
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx
import jwt
from jwt import PyJWKClient

from gost_thread.http_api.auth import (
    AuthPrincipal,
    AuthenticationError,
    IdentityVerifier,
    OIDCVerifier,
)

logger = logging.getLogger(__name__)


class OIDCBFFError(ValueError):
    """Raised when an interactive OIDC operation cannot be completed."""


@dataclass(frozen=True, slots=True)
class OIDCDiscovery:
    authorization_endpoint: str
    token_endpoint: str
    jwks_uri: str
    revocation_endpoint: str | None = None
    end_session_endpoint: str | None = None


@dataclass(frozen=True, slots=True)
class OIDCLoginRequest:
    transaction_id: str
    state: str
    nonce: str
    code_verifier: str
    authorization_url: str


@dataclass(frozen=True, slots=True)
class OIDCTokenSet:
    access_token: str
    refresh_token: str | None
    id_token: str | None
    expires_at: datetime
    principal: AuthPrincipal


def _pkce_challenge(code_verifier: str) -> str:
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _token_response_string(
    payload: dict[str, Any],
    key: str,
    *,
    required: bool,
) -> str | None:
    value = payload.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise OIDCBFFError(f"OIDC token response has invalid {key}")
    return value.strip()


class OIDCBFFClient:
    """Exchange authorization codes and refresh tokens on the server."""

    def __init__(
        self,
        *,
        issuer: str,
        audience: str,
        client_id: str,
        redirect_uri: str,
        scope: str,
        client_secret: str | None = None,
        post_logout_redirect_uri: str | None = None,
        token_endpoint_auth_method: str = "none",
        jwks_url: str | None = None,
        ca_bundle: str | None = None,
        algorithms: tuple[str, ...] = ("RS256",),
        roles_claim: str = "groups",
        authorized_party: str | None = None,
        timeout: float = 10.0,
        verifier: IdentityVerifier | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.issuer = issuer.rstrip("/")
        self.audience = audience
        self.client_id = client_id
        self.redirect_uri = redirect_uri
        self.scope = scope
        self.client_secret = client_secret
        self.post_logout_redirect_uri = post_logout_redirect_uri
        self.token_endpoint_auth_method = token_endpoint_auth_method
        self.jwks_url = jwks_url
        self.algorithms = algorithms
        self.roles_claim = roles_claim
        self.authorized_party = authorized_party
        self.timeout = timeout
        self._ssl_context = (
            ssl.create_default_context(cafile=ca_bundle)
            if ca_bundle is not None
            else None
        )
        self.verifier = verifier or OIDCVerifier(
            issuer=self.issuer,
            audience=self.audience,
            jwks_url=self.jwks_url,
            ca_bundle=ca_bundle,
            algorithms=self.algorithms,
            roles_claim=self.roles_claim,
            authorized_party=self.authorized_party,
        )
        self.http_client = http_client
        self._discovery: OIDCDiscovery | None = None
        self._discovery_lock = asyncio.Lock()
        self._jwks_client: PyJWKClient | None = None
        self._jwks_lock = asyncio.Lock()

    async def discovery(self) -> OIDCDiscovery:
        if self._discovery is not None:
            return self._discovery
        async with self._discovery_lock:
            if self._discovery is not None:
                return self._discovery
            url = (
                f"{self.issuer}/.well-known/openid-configuration"
            )
            try:
                response = await self._request("GET", url)
                response.raise_for_status()
                document = response.json()
            except (httpx.HTTPError, ValueError) as exc:
                logger.warning(
                    "OIDC discovery request failed for %s: %s",
                    url,
                    exc,
                )
                raise OIDCBFFError(
                    "could not load OIDC discovery document"
                ) from exc
            if not isinstance(document, dict):
                raise OIDCBFFError(
                    "OIDC discovery document must be an object"
                )
            authorization_endpoint = self._endpoint(
                document,
                "authorization_endpoint",
                required=True,
            )
            token_endpoint = self._endpoint(
                document,
                "token_endpoint",
                required=True,
            )
            jwks_uri = self.jwks_url or self._endpoint(
                document,
                "jwks_uri",
                required=True,
            )
            assert authorization_endpoint is not None
            assert token_endpoint is not None
            assert jwks_uri is not None
            self._discovery = OIDCDiscovery(
                authorization_endpoint=authorization_endpoint,
                token_endpoint=token_endpoint,
                jwks_uri=jwks_uri,
                revocation_endpoint=self._endpoint(
                    document,
                    "revocation_endpoint",
                    required=False,
                ),
                end_session_endpoint=self._endpoint(
                    document,
                    "end_session_endpoint",
                    required=False,
                ),
            )
            return self._discovery

    async def begin_login(self, *, return_to: str | None) -> OIDCLoginRequest:
        discovery = await self.discovery()
        transaction_id = secrets.token_urlsafe(32)
        state = secrets.token_urlsafe(24)
        nonce = secrets.token_urlsafe(24)
        code_verifier = secrets.token_urlsafe(48)
        query = urlencode(
            {
                "response_type": "code",
                "client_id": self.client_id,
                "redirect_uri": self.redirect_uri,
                "scope": self.scope,
                "state": state,
                "nonce": nonce,
                "code_challenge": _pkce_challenge(code_verifier),
                "code_challenge_method": "S256",
            }
        )
        separator = "&" if "?" in discovery.authorization_endpoint else "?"
        return OIDCLoginRequest(
            transaction_id=transaction_id,
            state=state,
            nonce=nonce,
            code_verifier=code_verifier,
            authorization_url=(
                f"{discovery.authorization_endpoint}{separator}{query}"
            ),
        )

    async def exchange_code(
        self,
        *,
        code: str,
        code_verifier: str,
        nonce: str,
    ) -> OIDCTokenSet:
        discovery = await self.discovery()
        payload = await self._token_request(
            discovery.token_endpoint,
            {
                "grant_type": "authorization_code",
                "code": code,
                "redirect_uri": self.redirect_uri,
                "code_verifier": code_verifier,
            },
        )
        token_set = self._token_set(payload)
        if token_set.id_token is None:
            raise OIDCBFFError(
                "OIDC token response did not include an ID token"
            )
        await self._verify_id_token(token_set.id_token, nonce=nonce)
        return token_set

    async def refresh(self, refresh_token: str) -> OIDCTokenSet:
        discovery = await self.discovery()
        payload = await self._token_request(
            discovery.token_endpoint,
            {
                "grant_type": "refresh_token",
                "refresh_token": refresh_token,
            },
        )
        token_set = self._token_set(payload)
        if token_set.id_token is not None:
            await self._verify_id_token(token_set.id_token, nonce=None)
        return token_set

    async def revoke(self, token: str) -> None:
        discovery = await self.discovery()
        if discovery.revocation_endpoint is None:
            return
        data = {
            "token": token,
            "token_type_hint": "refresh_token",
        }
        auth: httpx.BasicAuth | None = None
        if self.token_endpoint_auth_method == "client_secret_basic":
            assert self.client_secret is not None
            auth = httpx.BasicAuth(self.client_id, self.client_secret)
        else:
            data["client_id"] = self.client_id
            if (
                self.token_endpoint_auth_method == "client_secret_post"
                and self.client_secret is not None
            ):
                data["client_secret"] = self.client_secret
        try:
            response = await self._request(
                "POST",
                discovery.revocation_endpoint,
                data=data,
                auth=auth,
            )
            response.raise_for_status()
        except httpx.HTTPError as exc:
            raise OIDCBFFError(
                "OIDC token revocation failed"
            ) from exc

    async def logout_url(self, id_token: str | None) -> str | None:
        discovery = await self.discovery()
        if discovery.end_session_endpoint is None:
            return self.post_logout_redirect_uri
        parameters: dict[str, str] = {
            "client_id": self.client_id,
        }
        if id_token is not None:
            parameters["id_token_hint"] = id_token
        if self.post_logout_redirect_uri is not None:
            parameters["post_logout_redirect_uri"] = (
                self.post_logout_redirect_uri
            )
        separator = (
            "&" if "?" in discovery.end_session_endpoint else "?"
        )
        return (
            f"{discovery.end_session_endpoint}{separator}"
            f"{urlencode(parameters)}"
        )

    async def _token_request(
        self,
        endpoint: str,
        parameters: dict[str, str],
    ) -> dict[str, Any]:
        data = {
            **parameters,
            "client_id": self.client_id,
        }
        auth: httpx.BasicAuth | None = None
        if self.token_endpoint_auth_method == "client_secret_basic":
            assert self.client_secret is not None
            auth = httpx.BasicAuth(self.client_id, self.client_secret)
            data.pop("client_id", None)
        elif self.token_endpoint_auth_method == "client_secret_post":
            assert self.client_secret is not None
            data["client_secret"] = self.client_secret
        try:
            response = await self._request(
                "POST",
                endpoint,
                data=data,
                auth=auth,
            )
            response.raise_for_status()
            document = response.json()
        except (httpx.HTTPError, ValueError) as exc:
            raise OIDCBFFError("OIDC token exchange failed") from exc
        if not isinstance(document, dict):
            raise OIDCBFFError(
                "OIDC token endpoint response must be an object"
            )
        if document.get("error"):
            raise OIDCBFFError(
                "OIDC token endpoint rejected the request"
            )
        return document

    def _token_set(self, payload: dict[str, Any]) -> OIDCTokenSet:
        access_token = _token_response_string(
            payload,
            "access_token",
            required=True,
        )
        assert access_token is not None
        try:
            principal = self.verifier.verify(access_token)
        except AuthenticationError as exc:
            raise OIDCBFFError(
                "OIDC access token validation failed"
            ) from exc
        expires_in = payload.get("expires_in", 300)
        if isinstance(expires_in, bool) or not isinstance(
            expires_in,
            (int, float),
        ):
            raise OIDCBFFError(
                "OIDC token response has invalid expires_in"
            )
        if expires_in <= 0:
            raise OIDCBFFError(
                "OIDC token response has non-positive expires_in"
            )
        return OIDCTokenSet(
            access_token=access_token,
            refresh_token=_token_response_string(
                payload,
                "refresh_token",
                required=False,
            ),
            id_token=_token_response_string(
                payload,
                "id_token",
                required=False,
            ),
            expires_at=datetime.now(UTC) + timedelta(
                seconds=float(expires_in)
            ),
            principal=principal,
        )

    async def _verify_id_token(
        self,
        id_token: str,
        *,
        nonce: str | None,
    ) -> dict[str, Any]:
        try:
            jwks_client = await self._get_jwks_client()
            signing_key = await asyncio.to_thread(
                jwks_client.get_signing_key_from_jwt,
                id_token,
            )
            claims = jwt.decode(
                id_token,
                signing_key.key,
                algorithms=list(self.algorithms),
                audience=self.client_id,
                issuer=self.issuer,
                leeway=10,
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
        except (jwt.PyJWTError, ValueError, httpx.HTTPError) as exc:
            raise OIDCBFFError("OIDC ID token validation failed") from exc
        if nonce is not None and not secrets.compare_digest(
            str(claims.get("nonce", "")),
            nonce,
        ):
            raise OIDCBFFError("OIDC ID token nonce does not match")
        if (
            self.authorized_party is not None
            and claims.get("azp") is not None
            and claims.get("azp") != self.authorized_party
        ):
            raise OIDCBFFError(
                "OIDC ID token was issued to an unexpected client"
            )
        return claims

    async def _get_jwks_client(self) -> PyJWKClient:
        if self._jwks_client is not None:
            return self._jwks_client
        async with self._jwks_lock:
            if self._jwks_client is None:
                discovery = await self.discovery()
                self._jwks_client = PyJWKClient(
                    discovery.jwks_uri,
                    cache_keys=True,
                    cache_jwk_set=True,
                    lifespan=300,
                    timeout=10,
                    ssl_context=self._ssl_context,
                )
            return self._jwks_client

    async def _request(
        self,
        method: str,
        url: str,
        **kwargs: Any,
    ) -> httpx.Response:
        if self.http_client is not None:
            return await self.http_client.request(method, url, **kwargs)
        async with httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            verify=self._ssl_context or True,
        ) as client:
            return await client.request(method, url, **kwargs)

    @staticmethod
    def _endpoint(
        document: dict[str, Any],
        key: str,
        *,
        required: bool,
    ) -> str | None:
        value = document.get(key)
        if value is None and not required:
            return None
        if not isinstance(value, str) or not value.strip():
            raise OIDCBFFError(
                f"OIDC discovery document has no {key}"
            )
        parsed = urlsplit(value)
        if (
            parsed.scheme not in {"http", "https"}
            or not parsed.netloc
            or parsed.username is not None
            or parsed.password is not None
        ):
            raise OIDCBFFError(
                f"OIDC discovery document has invalid {key}"
            )
        return value
