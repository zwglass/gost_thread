"""FastAPI application for remote GOST Thread management."""

from __future__ import annotations

import asyncio
import ipaddress
import secrets
import socket
import threading
from collections.abc import Iterator
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx
from fastapi import (
    APIRouter,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
)
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import (
    FileResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.exceptions import HTTPException as StarletteHTTPException

from gost_thread import __version__
from gost_thread.base_apis.baseapi_install_gost import (
    GostBinConfigError,
    GostBinNotExecutableError,
    GostConfigError,
    GostInstallError,
    GostPermissionError,
    GostSystemdError,
)
from gost_thread.base_apis.baseapi_install_miners import (
    MinerArchiveError,
    MinerAssetError,
    MinerDigestError,
    MinerDownloadError,
    MinerInstallError,
    MinerNotInstalledError,
    UnknownMinerError,
)
from gost_thread.base_apis.baseapi_service_control import (
    InvalidMinerServiceArgumentError,
    MinerServiceControlError,
)
from gost_thread.base_apis.baseapi_switch_profile import (
    ProfileCommandError,
    ProfileConfigError,
    ProfilePermissionError,
    ProfileSwitchError,
    UnknownProfileError,
)
from gost_thread.http_api.auth import (
    AuthPrincipal,
    AuthenticationError,
    IdentityVerifier,
    OIDCVerifier,
)
from gost_thread.http_api.gateway_store import (
    GatewayStore,
    GatewayStoreError,
    InvalidEnrollmentCode,
    NodeRecord,
    NodeNotFound,
    NodeStatusSnapshot,
    UserRecord,
)
from gost_thread.http_api.gateway_session import (
    ActiveGatewaySession,
    GatewaySessionError,
    GatewaySessionForbidden,
    GatewaySessionManager,
    GatewaySessionNotFound,
)
from gost_thread.http_api.models import (
    ApiEnvelope,
    ApiError,
    EnrollmentCodeRequest,
    MinerBatchRequest,
    MinerLifecycleRequest,
    NodeEnrollmentRequest,
    ProfileActivationRequest,
    ServiceActionName,
    ServiceInstallRequest,
)
from gost_thread.base_utils.request_signature import (
    ReplayCache,
    SignatureError,
    derive_node_signing_key,
    sign_request,
    verify_signed_request,
)
from gost_thread.http_api.service import HTTPAPIService
from gost_thread.http_api.settings import APIRole, APISettings
from gost_thread.http_api.oidc_bff import OIDCBFFClient, OIDCBFFError


CSRF_COOKIE_NAME: str = "__Host-gost_csrf"
CSRF_HEADER_NAME: str = "X-CSRF-Token"
LOGIN_TRANSACTION_COOKIE_NAME: str = "__Host-gost_oidc"
SAFE_HTTP_METHODS: frozenset[str] = frozenset({"GET", "HEAD", "OPTIONS"})


class OperationBusyError(RuntimeError):
    """Raised when another mutating HTTP request is still running."""


@dataclass(slots=True)
class APIState:
    """Mutable process state shared by request handlers."""

    settings: APISettings
    service: HTTPAPIService
    operation_lock: threading.Lock
    oidc_verifier: IdentityVerifier | None
    oidc_bff: OIDCBFFClient | None
    session_manager: GatewaySessionManager | None
    gateway_store: GatewayStore | None
    replay_cache: ReplayCache


def _state(request: Request) -> APIState:
    return request.app.state.api


def _request_id(request: Request) -> str:
    return request.state.request_id


def _envelope(
    request: Request,
    *,
    ok: bool,
    data: Any = None,
    error: ApiError | None = None,
) -> dict[str, Any]:
    return ApiEnvelope(
        ok=ok,
        data=data,
        error=error,
        request_id=_request_id(request),
    ).model_dump(mode="json")


def _ok(request: Request, data: Any, *, status_code: int = 200) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        content=_envelope(request, ok=True, data=data),
    )


def _error(
    request: Request,
    *,
    status_code: int,
    error_type: str,
    message: str,
    details: Any = None,
    data: Any = None,
    headers: dict[str, str] | None = None,
) -> JSONResponse:
    return JSONResponse(
        status_code=status_code,
        headers=headers,
        content=_envelope(
            request,
            ok=False,
            data=data,
            error=ApiError(
                type=error_type,
                message=message,
                details=jsonable_encoder(details),
            ),
        ),
    )


def _bearer_token(authorization: str | None) -> str | None:
    if authorization is None or not authorization.startswith("Bearer "):
        return None
    token = authorization.removeprefix("Bearer ").strip()
    return token or None


def _matches_api_token(settings: APISettings, token: str | None) -> bool:
    expected = settings.api_token
    return (
        expected is not None
        and token is not None
        and secrets.compare_digest(token, expected)
    )


def _is_local_request(request: Request) -> bool:
    if (
        request.headers.get("X-Forwarded-For")
        or request.headers.get("X-Real-IP")
    ):
        return False
    host = request.client.host if request.client is not None else ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _peer_is_loopback(request: Request) -> bool:
    host = request.client.host if request.client is not None else ""
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def _origin(value: str) -> str | None:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return f"{parsed.scheme}://{parsed.netloc}"


def _gateway_public_url(request: Request) -> str | None:
    configured = _state(request).settings.gateway_url
    if configured is not None:
        return configured
    candidate = str(request.base_url).rstrip("/")
    return candidate if _origin(candidate) is not None else None


def _allowed_browser_origins(settings: APISettings) -> frozenset[str]:
    origins = {
        origin
        for value in settings.cors_origins
        if (origin := _origin(value)) is not None
    }
    if (
        settings.gateway_url is not None
        and (origin := _origin(settings.gateway_url)) is not None
    ):
        origins.add(origin)
    return frozenset(origins)


def _validated_return_to(
    settings: APISettings,
    value: str | None,
) -> str | None:
    if value is None or not value.strip():
        return None
    selected = value.strip()
    if "\r" in selected or "\n" in selected:
        raise HTTPException(status_code=422, detail="invalid return_to")
    if selected.startswith("/"):
        if selected.startswith("//"):
            raise HTTPException(status_code=422, detail="invalid return_to")
        return selected
    origin = _origin(selected)
    if origin is None or origin not in _allowed_browser_origins(settings):
        raise HTTPException(status_code=422, detail="invalid return_to")
    return selected


def _frontend_redirect_url(
    settings: APISettings,
    return_to: str | None,
) -> str:
    selected = _validated_return_to(settings, return_to)
    if selected is None:
        origins = [
            origin
            for value in settings.cors_origins
            if (origin := _origin(value)) is not None
        ]
        if origins:
            return origins[0] + "/"
        if settings.gateway_url is not None:
            return settings.gateway_url + "/"
        raise HTTPException(
            status_code=503,
            detail="gateway frontend redirect URL is not configured",
        )
    if selected.startswith("/"):
        origins = [
            origin
            for value in settings.cors_origins
            if (origin := _origin(value)) is not None
        ]
        base = (
            origins[0]
            if origins
            else str(settings.gateway_url or "").rstrip("/")
        )
        if not base:
            raise HTTPException(
                status_code=503,
                detail="gateway frontend redirect URL is not configured",
            )
        return f"{base.rstrip('/')}/{selected.lstrip('/')}"
    return selected


def _login_cookie_name(settings: APISettings) -> str:
    return (
        LOGIN_TRANSACTION_COOKIE_NAME
        if (
            settings.session_cookie_secure
            and settings.session_cookie_path == "/"
            and settings.session_cookie_domain is None
        )
        else "gost_oidc"
    )


def _csrf_cookie_name(settings: APISettings) -> str:
    return (
        CSRF_COOKIE_NAME
        if (
            settings.session_cookie_secure
            and settings.session_cookie_path == "/"
            and settings.session_cookie_domain is None
        )
        else "gost_csrf"
    )


def _set_browser_cookie(
    response: Response,
    settings: APISettings,
    *,
    name: str,
    value: str,
    max_age: int,
    http_only: bool,
) -> None:
    response.set_cookie(
        name,
        value,
        max_age=max_age,
        path=settings.session_cookie_path,
        domain=settings.session_cookie_domain,
        secure=settings.session_cookie_secure,
        httponly=http_only,
        samesite=settings.session_cookie_same_site,
    )


def _delete_browser_cookie(
    response: Response,
    settings: APISettings,
    *,
    name: str,
    http_only: bool,
) -> None:
    response.delete_cookie(
        name,
        path=settings.session_cookie_path,
        domain=settings.session_cookie_domain,
        secure=settings.session_cookie_secure,
        httponly=http_only,
        samesite=settings.session_cookie_same_site,
    )


def _clear_gateway_browser_cookies(
    response: Response,
    settings: APISettings,
) -> None:
    _delete_browser_cookie(
        response,
        settings,
        name=settings.session_cookie_name,
        http_only=True,
    )
    _delete_browser_cookie(
        response,
        settings,
        name=_csrf_cookie_name(settings),
        http_only=False,
    )


def _session_status_data(
    request: Request,
    session: ActiveGatewaySession,
) -> dict[str, Any]:
    settings = _state(request).settings
    user = session.record.user
    return {
        "authenticated": True,
        "user": {
            "issuer": user.issuer,
            "subject": user.subject,
            "display_name": user.display_name,
            "roles": list(user.roles),
        },
        "expires_at": session.record.session_expires_at,
        "csrf_token": request.cookies.get(
            _csrf_cookie_name(settings),
            "",
        ),
    }


def _validate_session_csrf(
    request: Request,
    settings: APISettings,
) -> None:
    if request.method in SAFE_HTTP_METHODS:
        return
    expected = request.cookies.get(_csrf_cookie_name(settings), "")
    supplied = request.headers.get(CSRF_HEADER_NAME, "")
    if (
        not expected
        or not supplied
        or not secrets.compare_digest(expected, supplied)
    ):
        raise HTTPException(status_code=403, detail="invalid CSRF token")
    origin = request.headers.get("Origin")
    if origin is not None and origin.rstrip("/") not in (
        _allowed_browser_origins(settings)
    ):
        raise HTTPException(
            status_code=403,
            detail="request origin is not allowed",
        )


async def _session_from_cookie(
    request: Request,
    *,
    auto_refresh: bool = True,
) -> ActiveGatewaySession:
    state = _state(request)
    if state.session_manager is None:
        raise HTTPException(
            status_code=503,
            detail="gateway Cookie session is not configured",
        )
    raw_id = request.cookies.get(state.settings.session_cookie_name, "")
    if not raw_id:
        raise _unauthorized("missing gateway session")
    try:
        session = (
            await state.session_manager.authenticate(raw_id)
            if auto_refresh
            else await state.session_manager.load(raw_id)
        )
    except GatewaySessionForbidden as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (GatewaySessionNotFound, GatewaySessionError) as exc:
        raise _unauthorized(str(exc)) from exc
    _validate_session_csrf(request, state.settings)
    request.state.gateway_session = session
    request.state.principal = session.principal
    return session


def _gateway_source_allowed(request: Request, settings: APISettings) -> bool:
    if not settings.gateway_allowed_sources:
        return True
    if _peer_is_loopback(request):
        return True
    if request.client is None:
        return False
    try:
        source = ipaddress.ip_address(
            request.client.host.split("%", 1)[0]
        )
    except ValueError:
        return False
    return any(
        source in ipaddress.ip_network(value, strict=False)
        for value in settings.gateway_allowed_sources
    )


def _local_principal() -> AuthPrincipal:
    return AuthPrincipal(
        issuer="gost-thread",
        subject="local-admin",
        display_name="Local administrator",
        roles=("platform-admin",),
        method="local-token",
    )


def _unauthorized(message: str) -> HTTPException:
    return HTTPException(
        status_code=401,
        detail=message,
        headers={"WWW-Authenticate": "Bearer"},
    )


async def _authenticate_gateway_user(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> AuthPrincipal:
    state = _state(request)
    token = _bearer_token(authorization)
    if token is not None and _matches_api_token(state.settings, token):
        if not _is_local_request(request):
            raise _unauthorized(
                "local API token is only accepted from loopback"
            )
        principal = _local_principal()
    elif token is not None and state.oidc_verifier is not None:
        try:
            principal = state.oidc_verifier.verify(token)
        except AuthenticationError as exc:
            raise _unauthorized(str(exc)) from exc
        required_roles = state.settings.oidc_required_roles
        if required_roles and not any(
            role in principal.roles for role in required_roles
        ):
            raise HTTPException(
                status_code=403,
                detail=(
                    "OIDC identity requires one of roles: "
                    + ", ".join(required_roles)
                ),
            )
    elif token is None and state.session_manager is not None:
        session = await _session_from_cookie(request)
        return session.principal
    else:
        raise _unauthorized(
            "missing gateway session"
            if token is None
            else "invalid bearer token"
        )
    request.state.principal = principal
    return principal


async def _authenticate_gateway_machine(request: Request) -> AuthPrincipal:
    """Authenticate a registered node for gateway artifact downloads."""

    state = _state(request)
    settings = state.settings
    if (
        settings.role is not APIRole.GATEWAY
        or state.gateway_store is None
        or not settings.gateway_signing_key
    ):
        raise HTTPException(status_code=404, detail="gateway not enabled")
    node_id = request.headers.get("X-GOST-Gateway-Node", "").strip()
    if not node_id:
        raise HTTPException(
            status_code=401,
            detail="missing machine signature",
        )
    try:
        node = state.gateway_store.get_node(node_id)
    except NodeNotFound as exc:
        raise HTTPException(
            status_code=401,
            detail="unknown machine identity",
        ) from exc
    if node.status != "active" or node.revoked_at is not None:
        raise HTTPException(status_code=403, detail="machine is revoked")
    body = await request.body()
    target = request.url.path
    if request.url.query:
        target = f"{target}?{request.url.query}"
    try:
        identity = verify_signed_request(
            headers=request.headers,
            method=request.method,
            target=target,
            body=body,
            secret=derive_node_signing_key(
                settings.gateway_signing_key,
                node.id,
            ),
            expected_node_id=node.id,
            max_age=settings.signature_max_age,
            replay_cache=state.replay_cache,
        )
    except SignatureError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc
    expected_identity = f"node:{node.id}"
    if not secrets.compare_digest(identity, expected_identity):
        raise HTTPException(
            status_code=401,
            detail="machine signature identity is invalid",
        )
    principal = AuthPrincipal(
        issuer="gost-thread-gateway",
        subject=expected_identity,
        display_name=f"Node {node.id}",
        roles=("machine", "miner-artifact-reader"),
        method="gateway-signature",
    )
    request.state.principal = principal
    state.gateway_store.touch_node(node.id)
    return principal


async def _authenticate_backend(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> AuthPrincipal:
    state = _state(request)
    settings = state.settings
    if (
        settings.role is APIRole.NODE
        and not _gateway_source_allowed(request, settings)
    ):
        raise HTTPException(
            status_code=403,
            detail="request source is not an allowed gateway",
        )
    token = _bearer_token(authorization)
    if settings.role is APIRole.STANDALONE:
        if settings.api_token is None:
            principal = AuthPrincipal(
                issuer="gost-thread",
                subject="anonymous",
                display_name="Anonymous local caller",
                roles=("local-user",),
                method="disabled",
            )
        elif _matches_api_token(settings, token):
            principal = _local_principal()
        else:
            raise _unauthorized(
                "missing bearer token"
                if token is None
                else "invalid bearer token"
            )
        request.state.principal = principal
        return principal

    if _matches_api_token(settings, token):
        if not _is_local_request(request):
            raise _unauthorized(
                "local API token is only accepted from loopback"
            )
        principal = _local_principal()
        request.state.principal = principal
        return principal

    if (
        settings.role is APIRole.NODE
        and settings.node_id is not None
        and settings.node_signing_key is not None
    ):
        body = await request.body()
        target = request.url.path
        if request.url.query:
            target = f"{target}?{request.url.query}"
        try:
            identity = verify_signed_request(
                headers=request.headers,
                method=request.method,
                target=target,
                body=body,
                secret=settings.node_signing_key,
                expected_node_id=settings.node_id,
                max_age=settings.signature_max_age,
                replay_cache=state.replay_cache,
            )
        except SignatureError as exc:
            raise _unauthorized(str(exc)) from exc
        principal = AuthPrincipal(
            issuer="gost-thread-gateway",
            subject=identity,
            display_name=identity,
            roles=("gateway-user",),
            method="gateway-signature",
        )
        request.state.principal = principal
        return principal

    raise _unauthorized("no valid gateway signature or local token")


@contextmanager
def _mutation(state: APIState) -> Iterator[None]:
    if not state.operation_lock.acquire(blocking=False):
        raise OperationBusyError(
            "another mutating operation is already running"
        )
    try:
        yield
    finally:
        state.operation_lock.release()


def _operation_response(
    request: Request,
    data: dict[str, Any],
    *,
    success_status: int = 200,
) -> JSONResponse:
    if data.get("succeeded"):
        return _ok(request, data, status_code=success_status)
    status_name = str(data.get("status", "failed"))
    status_code = 404 if status_name == "not-installed" else 409
    return _error(
        request,
        status_code=status_code,
        error_type="OperationFailed",
        message=str(data.get("error") or data.get("message") or status_name),
        data=data,
    )


def _diagnostic_response(
    request: Request,
    result: Any,
) -> JSONResponse:
    data = result.to_dict()
    if result.succeeded:
        return _ok(request, data)
    return _error(
        request,
        status_code=502,
        error_type="DiagnosticCommandError",
        message=result.stderr or "diagnostic command failed",
        data=data,
    )


def _exception_status(exc: Exception) -> int:
    if isinstance(exc, GatewayStoreError):
        return 500
    if isinstance(exc, ProfilePermissionError | GostPermissionError):
        return 403
    if isinstance(
        exc,
        UnknownProfileError | MinerNotInstalledError | UnknownMinerError,
    ):
        return 404
    if isinstance(
        exc,
        InvalidMinerServiceArgumentError | ValueError,
    ):
        return 422
    if isinstance(
        exc,
        GostBinNotExecutableError | GostConfigError | ProfileConfigError,
    ):
        return 422
    if isinstance(
        exc,
        GostSystemdError
        | ProfileCommandError
        | MinerDownloadError
        | MinerAssetError
        | MinerDigestError
        | MinerArchiveError
        | MinerServiceControlError,
    ):
        return 502
    if isinstance(exc, GostInstallError | MinerInstallError | ProfileSwitchError):
        return 502
    if isinstance(exc, OSError):
        return 500
    return 500


def _normalize_node_endpoint(
    settings: APISettings,
    value: str,
) -> str:
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise ValueError("node endpoint must be an HTTP or HTTPS URL")
    if parsed.scheme != "https" and not settings.gateway_allow_node_http:
        raise ValueError(
            "node endpoint must use HTTPS unless "
            "GOST_THREAD_GATEWAY_ALLOW_NODE_HTTP=1"
        )
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("node endpoint must not contain credentials")
    if parsed.query or parsed.fragment:
        raise ValueError("node endpoint must not contain query or fragment")
    hostname = parsed.hostname.lower()
    port = parsed.port
    authority = f"{hostname}:{port}" if port is not None else hostname
    allowed = settings.gateway_allowed_node_hosts
    if allowed and hostname not in allowed and authority not in allowed:
        raise ValueError("node endpoint host is not allowed by the gateway")
    path = parsed.path.rstrip("/")
    return urlunsplit(
        (
            parsed.scheme,
            parsed.netloc,
            path,
            "",
            "",
        )
    )


def _verified_node_ips(node: NodeRecord) -> tuple[str, ...]:
    parsed = urlsplit(node.endpoint)
    if parsed.hostname is None:
        return ()
    host = parsed.hostname
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    addresses: set[str] = set()
    try:
        literal = ipaddress.ip_address(host.split("%", 1)[0])
    except ValueError:
        try:
            records = socket.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
            )
        except OSError:
            return ()
        for record in records:
            address = str(record[4][0]).split("%", 1)[0]
            try:
                addresses.add(str(ipaddress.ip_address(address)))
            except ValueError:
                continue
    else:
        addresses.add(str(literal))
    return tuple(
        sorted(
            addresses,
            key=lambda value: (
                ipaddress.ip_address(value).version,
                int(ipaddress.ip_address(value)),
            ),
        )
    )


def _gateway_user_record(request: Request) -> UserRecord:
    state = _state(request)
    if state.gateway_store is None:
        raise HTTPException(
            status_code=503,
            detail="gateway store is not available",
        )
    principal = request.state.principal
    if not isinstance(principal, AuthPrincipal):
        raise HTTPException(status_code=401, detail="missing user identity")
    return state.gateway_store.upsert_user(principal)


async def _refresh_node_status(
    state: APIState,
    client: httpx.AsyncClient,
    node: NodeRecord,
    *,
    actor_identity: str = "gateway-status-poller",
) -> NodeStatusSnapshot:
    store = state.gateway_store
    assert store is not None
    target = "/api/v1/status"
    signed = sign_request(
        secret=derive_node_signing_key(
            state.settings.gateway_signing_key or "",
            node.id,
        ),
        method="GET",
        target=target,
        body=b"",
        node_id=node.id,
        user_identity=actor_identity,
    )
    observed_at = datetime.now(UTC).isoformat()
    try:
        response = await client.get(
            f"{node.endpoint.rstrip('/')}{target}",
            headers={
                "User-Agent": "gost-thread-gateway-status",
                **signed.headers,
            },
        )
        response.raise_for_status()
        document = response.json()
        if not document.get("ok") or not isinstance(document.get("data"), dict):
            raise ValueError("node returned an invalid status envelope")
    except (httpx.HTTPError, ValueError) as exc:
        return store.store_node_status(
            node.id,
            observed_at=observed_at,
            reachable=False,
            error=str(exc),
        )
    store.touch_node(node.id)
    return store.store_node_status(
        node.id,
        observed_at=observed_at,
        reachable=True,
        payload=document["data"],
    )


async def _refresh_gateway_statuses(
    state: APIState,
    client: httpx.AsyncClient,
) -> tuple[NodeStatusSnapshot, ...]:
    store = state.gateway_store
    assert store is not None
    nodes = tuple(
        node
        for node in store.list_nodes()
        if node.status == "active" and node.revoked_at is None
    )
    semaphore = asyncio.Semaphore(8)

    async def refresh(node: NodeRecord) -> NodeStatusSnapshot:
        async with semaphore:
            return await _refresh_node_status(state, client, node)

    return tuple(await asyncio.gather(*(refresh(node) for node in nodes)))


async def _gateway_status_loop(
    state: APIState,
    client: httpx.AsyncClient,
) -> None:
    while True:
        try:
            await _refresh_gateway_statuses(state, client)
        except asyncio.CancelledError:
            raise
        except Exception:
            pass
        await asyncio.sleep(state.settings.gateway_status_poll_seconds)


def _status_response_data(
    store: GatewayStore,
    snapshots: tuple[NodeStatusSnapshot, ...],
) -> list[dict[str, Any]]:
    by_node = {snapshot.node_id: snapshot for snapshot in snapshots}
    result: list[dict[str, Any]] = []
    for node in store.list_nodes():
        if node.status != "active" or node.revoked_at is not None:
            continue
        snapshot = by_node.get(node.id)
        payload = {} if snapshot is None else snapshot.payload
        result.append(
            {
                **node.to_dict(),
                "observed_at": (
                    None if snapshot is None else snapshot.observed_at
                ),
                "reachable": (
                    False if snapshot is None else snapshot.reachable
                ),
                "error": None if snapshot is None else snapshot.error,
                "active_pool": payload.get("active_pool"),
                "active_miner": payload.get("active_miner"),
                "mining_running": payload.get("mining_running", False),
                "services": payload.get("services", []),
            }
        )
    return result


def create_app(
    settings: APISettings | None = None,
    *,
    service: HTTPAPIService | None = None,
    oidc_verifier: IdentityVerifier | None = None,
    oidc_bff: OIDCBFFClient | None = None,
    session_manager: GatewaySessionManager | None = None,
    gateway_store: GatewayStore | None = None,
    gateway_http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    """Create one FastAPI application with explicit or environment settings."""

    selected_settings = settings or APISettings.from_environment()
    selected_service = service or HTTPAPIService(selected_settings)
    if (selected_settings.oidc_issuer is None) != (
        selected_settings.oidc_audience is None
    ):
        raise ValueError(
            "OIDC issuer and audience must be configured together"
        )
    selected_verifier = oidc_verifier
    if (
        selected_verifier is None
        and selected_settings.oidc_issuer is not None
        and selected_settings.oidc_audience is not None
    ):
        selected_verifier = OIDCVerifier(
            issuer=selected_settings.oidc_issuer,
            audience=selected_settings.oidc_audience,
            jwks_url=selected_settings.oidc_jwks_url,
            ca_bundle=(
                str(selected_settings.oidc_ca_bundle)
                if selected_settings.oidc_ca_bundle is not None
                else None
            ),
            algorithms=selected_settings.oidc_algorithms,
            roles_claim=selected_settings.oidc_roles_claim,
            authorized_party=selected_settings.oidc_authorized_party,
        )
    selected_store = gateway_store
    selected_bff = oidc_bff
    selected_session_manager = session_manager
    if selected_settings.role is APIRole.GATEWAY:
        if (
            not selected_settings.gateway_signing_key
            or len(selected_settings.gateway_signing_key.encode("utf-8")) < 32
        ):
            raise ValueError(
                "GOST_THREAD_GATEWAY_SIGNING_KEY must contain at least "
                "32 bytes in gateway role"
            )
        if selected_settings.gateway_db is None:
            raise ValueError("gateway database path is required")
        if not selected_settings.gateway_allowed_node_hosts:
            raise ValueError(
                "gateway role requires "
                "GOST_THREAD_GATEWAY_ALLOWED_NODE_HOSTS"
            )
        if (
            selected_settings.gateway_enrollment_code is not None
            and len(selected_settings.gateway_enrollment_code) < 32
        ):
            raise ValueError(
                "gateway enrollment_code must contain at least 32 characters"
            )
        if (
            not selected_settings.cors_origins
            or "*" in selected_settings.cors_origins
        ):
            raise ValueError(
                "gateway role requires an explicit "
                "GOST_THREAD_CORS_ORIGINS allowlist"
            )
        if selected_store is None:
            selected_store = GatewayStore(selected_settings.gateway_db)
        if (
            selected_verifier is None
            and selected_settings.api_token is None
        ):
            raise ValueError(
                "gateway role requires OIDC or a local API token"
            )
    if (selected_bff is None) != (selected_session_manager is None):
        raise ValueError(
            "oidc_bff and session_manager must be provided together"
        )
    if (
        selected_bff is None
        and selected_session_manager is None
        and selected_settings.oidc_bff_configured
        and selected_store is not None
        and selected_verifier is not None
    ):
        selected_bff = OIDCBFFClient(
            issuer=selected_settings.oidc_issuer or "",
            audience=selected_settings.oidc_audience or "",
            client_id=selected_settings.oidc_client_id or "",
            redirect_uri=selected_settings.oidc_redirect_uri or "",
            scope=selected_settings.oidc_scope,
            client_secret=selected_settings.oidc_client_secret,
            post_logout_redirect_uri=(
                selected_settings.oidc_post_logout_redirect_uri
            ),
            token_endpoint_auth_method=(
                selected_settings.oidc_token_endpoint_auth_method
            ),
            jwks_url=selected_settings.oidc_jwks_url,
            ca_bundle=(
                str(selected_settings.oidc_ca_bundle)
                if selected_settings.oidc_ca_bundle is not None
                else None
            ),
            algorithms=selected_settings.oidc_algorithms,
            roles_claim=selected_settings.oidc_roles_claim,
            authorized_party=selected_settings.oidc_authorized_party,
            timeout=selected_settings.timeout,
            verifier=selected_verifier,
        )
        selected_session_manager = GatewaySessionManager(
            settings=selected_settings,
            store=selected_store,
            oidc_bff=selected_bff,
        )
    gateway_status_client = gateway_http_client
    gateway_status_task: asyncio.Task[None] | None = None

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> Any:
        nonlocal gateway_status_client, gateway_status_task
        if selected_settings.role is APIRole.GATEWAY:
            assert selected_store is not None
            selected_store.cleanup_expired_gateway_state()
            if gateway_status_client is None:
                gateway_status_client = httpx.AsyncClient(
                    timeout=selected_settings.timeout,
                    follow_redirects=False,
                )
            gateway_status_task = asyncio.create_task(
                _gateway_status_loop(
                    _app.state.api,
                    gateway_status_client,
                )
            )
        try:
            yield
        finally:
            if gateway_status_task is not None:
                gateway_status_task.cancel()
                try:
                    await gateway_status_task
                except asyncio.CancelledError:
                    pass
            if gateway_http_client is None and gateway_status_client is not None:
                await gateway_status_client.aclose()

    if selected_settings.role is APIRole.NODE and (
        selected_settings.node_id is None
        or selected_settings.node_signing_key is None
        or len(selected_settings.node_signing_key.encode("utf-8")) < 32
    ):
        raise ValueError(
            "node role requires node_id and a signing_key of at least "
            "32 bytes from node-auth.toml"
        )
    app = FastAPI(
        title="GOST Thread API",
        version=__version__,
        lifespan=lifespan,
        description=(
            "Local-first management API for GOST relay, Pearl miners, "
            "profiles, diagnostics, and systemd services."
        ),
    )
    app.state.api = APIState(
        settings=selected_settings,
        service=selected_service,
        operation_lock=threading.Lock(),
        oidc_verifier=selected_verifier,
        oidc_bff=selected_bff,
        session_manager=selected_session_manager,
        gateway_store=selected_store,
        replay_cache=ReplayCache(),
    )
    if selected_settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=list(selected_settings.cors_origins),
            allow_credentials=bool(
                selected_settings.cors_allow_credentials
            ),
            allow_methods=["*"],
            allow_headers=["*"],
            expose_headers=["X-Request-ID"],
        )

    @app.middleware("http")
    async def add_request_id(request: Request, call_next: Any) -> Any:
        supplied = request.headers.get("X-Request-ID", "").strip()
        request_id = (
            supplied
            if supplied and len(supplied) <= 128
            else uuid4().hex
        )
        request.state.request_id = request_id
        response = await call_next(request)
        response.headers["X-Request-ID"] = request_id
        return response

    @app.exception_handler(RequestValidationError)
    async def validation_error(
        request: Request,
        exc: RequestValidationError,
    ) -> JSONResponse:
        return _error(
            request,
            status_code=422,
            error_type="RequestValidationError",
            message="request validation failed",
            details=exc.errors(),
        )

    @app.exception_handler(StarletteHTTPException)
    async def http_error(
        request: Request,
        exc: StarletteHTTPException,
    ) -> JSONResponse:
        return _error(
            request,
            status_code=exc.status_code,
            error_type="HTTPError",
            message=str(exc.detail),
            headers=dict(exc.headers or {}),
        )

    @app.exception_handler(OperationBusyError)
    async def operation_busy(
        request: Request,
        exc: OperationBusyError,
    ) -> JSONResponse:
        return _error(
            request,
            status_code=409,
            error_type=type(exc).__name__,
            message=str(exc),
        )

    @app.exception_handler(Exception)
    async def unhandled_error(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        return _error(
            request,
            status_code=_exception_status(exc),
            error_type=type(exc).__name__,
            message=str(exc) or "internal server error",
        )

    @app.get("/health", tags=["health"])
    def liveness(request: Request) -> JSONResponse:
        state = _state(request)
        return _ok(
            request,
            {
                "status": "alive",
                "version": __version__,
                "time": datetime.now(UTC).isoformat(),
                "role": state.settings.role.value,
                "node_id": state.settings.node_id,
            },
        )

    @app.post("/api/v1/gateway/enroll", tags=["gateway"])
    def enroll_gateway_node(
        request: Request,
        body: NodeEnrollmentRequest,
    ) -> JSONResponse:
        state = _state(request)
        if (
            state.settings.role is not APIRole.GATEWAY
            or state.gateway_store is None
            or state.settings.gateway_signing_key is None
        ):
            raise HTTPException(status_code=404, detail="gateway not enabled")
        try:
            endpoint = _normalize_node_endpoint(
                state.settings,
                body.endpoint,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        configured_key = state.settings.gateway_enrollment_code
        if configured_key is not None and secrets.compare_digest(
            body.code,
            configured_key,
        ):
            node, owner_user_id = (
                state.gateway_store.enroll_with_shared_key(
                    name=body.name,
                    endpoint=endpoint,
                )
            )
            enrollment_method = "shared-key"
        else:
            try:
                node, owner_user_id = (
                    state.gateway_store.consume_enrollment_code(
                        body.code,
                        name=body.name,
                        endpoint=endpoint,
                    )
                )
            except InvalidEnrollmentCode as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            enrollment_method = "one-time-code"
        signing_key = derive_node_signing_key(
            state.settings.gateway_signing_key,
            node.id,
        )
        state.gateway_store.record_audit(
            actor_identity=None,
            node_id=node.id,
            action="node.enroll",
            result="success",
            request_id=_request_id(request),
            source_ip=(
                request.client.host if request.client is not None else None
            ),
        )
        return _ok(
            request,
            {
                "node": node.to_dict(),
                "owner_user_id": owner_user_id,
                "gateway_url": _gateway_public_url(request),
                "node_id": node.id,
                "node_signing_key": signing_key,
                "enrollment_method": enrollment_method,
            },
            status_code=201,
        )

    if selected_settings.role is APIRole.GATEWAY:
        gateway_router = APIRouter(
            prefix="/api/v1",
            dependencies=[Depends(_authenticate_gateway_user)],
        )
        miner_artifact_router = APIRouter(
            prefix="/api/v1/gateway/miners",
            dependencies=[Depends(_authenticate_gateway_machine)],
        )

        @app.get(
            "/api/v1/gateway/login",
            tags=["gateway-session"],
        )
        async def gateway_login(
            request: Request,
            return_to: str | None = None,
        ) -> RedirectResponse:
            state = _state(request)
            if state.session_manager is None:
                raise HTTPException(
                    status_code=503,
                    detail="gateway Cookie session is not configured",
                )
            selected_return_to = _validated_return_to(
                state.settings,
                return_to,
            )
            try:
                login = await state.session_manager.begin_login(
                    return_to=selected_return_to,
                )
            except OIDCBFFError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            response = RedirectResponse(
                login.authorization_url,
                status_code=302,
            )
            _set_browser_cookie(
                response,
                state.settings,
                name=_login_cookie_name(state.settings),
                value=login.transaction_id,
                max_age=600,
                http_only=True,
            )
            return response

        @app.get(
            "/api/v1/gateway/callback",
            tags=["gateway-session"],
        )
        async def gateway_callback(
            request: Request,
            code: str | None = None,
            state_value: Annotated[
                str | None,
                Query(alias="state"),
            ] = None,
            error: str | None = None,
            error_description: str | None = None,
        ) -> RedirectResponse:
            api_state = _state(request)
            manager = api_state.session_manager
            if manager is None or api_state.oidc_bff is None:
                raise HTTPException(
                    status_code=503,
                    detail="gateway Cookie session is not configured",
                )
            transaction_id = request.cookies.get(
                _login_cookie_name(api_state.settings),
                "",
            )
            if not transaction_id or state_value is None:
                raise HTTPException(
                    status_code=400,
                    detail="missing OIDC login transaction",
                )
            try:
                transaction = manager.consume_login(
                    transaction_id=transaction_id,
                    state=state_value,
                )
            except GatewaySessionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            if error is not None:
                detail = error_description or error
                raise HTTPException(status_code=400, detail=detail)
            if code is None:
                raise HTTPException(
                    status_code=400,
                    detail="OIDC callback has no authorization code",
                )
            try:
                token_set = await api_state.oidc_bff.exchange_code(
                    code=code,
                    code_verifier=transaction.code_verifier,
                    nonce=transaction.nonce,
                )
            except OIDCBFFError as exc:
                raise HTTPException(status_code=502, detail=str(exc)) from exc
            try:
                raw_session_id, _session = manager.create(token_set)
            except GatewaySessionForbidden as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except GatewaySessionError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
            csrf_token = secrets.token_urlsafe(32)
            response = RedirectResponse(
                _frontend_redirect_url(
                    api_state.settings,
                    transaction.return_to,
                ),
                status_code=303,
            )
            _set_browser_cookie(
                response,
                api_state.settings,
                name=api_state.settings.session_cookie_name,
                value=raw_session_id,
                max_age=api_state.settings.session_ttl_seconds,
                http_only=True,
            )
            _set_browser_cookie(
                response,
                api_state.settings,
                name=_csrf_cookie_name(api_state.settings),
                value=csrf_token,
                max_age=api_state.settings.session_ttl_seconds,
                http_only=False,
            )
            _delete_browser_cookie(
                response,
                api_state.settings,
                name=_login_cookie_name(api_state.settings),
                http_only=True,
            )
            return response

        @app.get(
            "/api/v1/gateway/session",
            tags=["gateway-session"],
        )
        async def gateway_session_status(
            request: Request,
        ) -> JSONResponse:
            api_state = _state(request)
            manager = api_state.session_manager
            if manager is None:
                return _ok(
                    request,
                    {
                        "authenticated": False,
                    },
                )
            raw_session_id = request.cookies.get(
                api_state.settings.session_cookie_name,
                "",
            )
            if not raw_session_id:
                return _ok(request, {"authenticated": False})
            try:
                session = await manager.authenticate(raw_session_id)
            except (GatewaySessionNotFound, GatewaySessionError):
                response = _ok(
                    request,
                    {
                        "authenticated": False,
                    },
                )
                _clear_gateway_browser_cookies(
                    response,
                    api_state.settings,
                )
                return response
            csrf_name = _csrf_cookie_name(api_state.settings)
            csrf_token = request.cookies.get(csrf_name, "")
            generated_csrf = not csrf_token
            if generated_csrf:
                csrf_token = secrets.token_urlsafe(32)
            data = _session_status_data(request, session)
            data["csrf_token"] = csrf_token
            response = _ok(
                request,
                data,
            )
            if generated_csrf:
                _set_browser_cookie(
                    response,
                    api_state.settings,
                    name=csrf_name,
                    value=csrf_token,
                    max_age=api_state.settings.session_ttl_seconds,
                    http_only=False,
                )
            return response

        @app.post(
            "/api/v1/gateway/session/refresh",
            tags=["gateway-session"],
        )
        async def gateway_session_refresh(
            request: Request,
        ) -> JSONResponse:
            api_state = _state(request)
            session = await _session_from_cookie(
                request,
                auto_refresh=False,
            )
            manager = api_state.session_manager
            assert manager is not None
            try:
                refreshed = await manager.refresh(session.raw_id)
            except GatewaySessionForbidden as exc:
                raise HTTPException(status_code=403, detail=str(exc)) from exc
            except (GatewaySessionNotFound, GatewaySessionError) as exc:
                raise _unauthorized(str(exc)) from exc
            return _ok(
                request,
                _session_status_data(request, refreshed),
            )

        @app.post(
            "/api/v1/gateway/logout",
            tags=["gateway-session"],
        )
        async def gateway_logout(
            request: Request,
        ) -> JSONResponse:
            api_state = _state(request)
            session = await _session_from_cookie(
                request,
                auto_refresh=False,
            )
            manager = api_state.session_manager
            assert manager is not None
            logout_url = await manager.revoke(session.raw_id)
            response = _ok(
                request,
                {
                    "logged_out": True,
                    "logout_url": logout_url,
                },
            )
            _clear_gateway_browser_cookies(
                response,
                api_state.settings,
            )
            return response

        @app.get(
            "/api/v1/gateway/auth-config",
            tags=["gateway"],
        )
        def gateway_auth_config(request: Request) -> JSONResponse:
            settings = _state(request).settings
            gateway_url = _gateway_public_url(request)
            if (
                gateway_url is None
                or settings.oidc_issuer is None
                or settings.oidc_audience is None
                or settings.oidc_client_id is None
            ):
                raise HTTPException(
                    status_code=503,
                    detail="gateway OIDC configuration is incomplete",
                )
            return _ok(
                request,
                {
                    "gateway_url": gateway_url,
                    "role": settings.role.value,
                    "oidc": {
                        "issuer": settings.oidc_issuer,
                        "client_id": settings.oidc_client_id,
                        "audience": settings.oidc_audience,
                        "scope": settings.oidc_scope,
                    },
                },
            )

        def _artifact_exception(exc: MinerInstallError) -> HTTPException:
            if isinstance(exc, (UnknownMinerError, MinerAssetError)):
                status_code = 404
            elif isinstance(exc, MinerDigestError):
                status_code = 409
            else:
                status_code = 502
            return HTTPException(
                status_code=status_code,
                detail=str(exc),
            )

        @miner_artifact_router.get(
            "/{miner_id}/release",
            tags=["miner-artifacts"],
        )
        def gateway_miner_release(
            request: Request,
            miner_id: str,
            asset_name: str | None = None,
        ) -> JSONResponse:
            state = _state(request)
            try:
                artifact = state.service.resolve_miner_artifact(
                    miner_id,
                    asset_name=asset_name,
                )
            except MinerInstallError as exc:
                state.gateway_store.record_audit(
                    actor_identity=request.state.principal.identity,
                    node_id=request.headers.get("X-GOST-Gateway-Node"),
                    action="miner-artifact.resolve",
                    result=f"error:{type(exc).__name__}",
                    request_id=_request_id(request),
                    source_ip=(
                        request.client.host
                        if request.client is not None
                        else None
                    ),
                )
                raise _artifact_exception(exc) from exc
            state.gateway_store.record_audit(
                actor_identity=request.state.principal.identity,
                node_id=request.headers.get("X-GOST-Gateway-Node"),
                action="miner-artifact.resolve",
                result=f"{miner_id}:{artifact.digest}",
                request_id=_request_id(request),
                source_ip=(
                    request.client.host
                    if request.client is not None
                    else None
                ),
            )
            return _ok(request, artifact.to_dict())

        @miner_artifact_router.get(
            "/{miner_id}/artifacts/{digest}",
            tags=["miner-artifacts"],
        )
        def gateway_miner_artifact(
            request: Request,
            miner_id: str,
            digest: str,
        ) -> FileResponse:
            state = _state(request)
            try:
                artifact = state.service.get_miner_artifact(
                    miner_id,
                    digest,
                )
            except MinerInstallError as exc:
                state.gateway_store.record_audit(
                    actor_identity=request.state.principal.identity,
                    node_id=request.headers.get("X-GOST-Gateway-Node"),
                    action="miner-artifact.download",
                    result=f"error:{type(exc).__name__}",
                    request_id=_request_id(request),
                    source_ip=(
                        request.client.host
                        if request.client is not None
                        else None
                    ),
                )
                raise _artifact_exception(exc) from exc
            state.gateway_store.record_audit(
                actor_identity=request.state.principal.identity,
                node_id=request.headers.get("X-GOST-Gateway-Node"),
                action="miner-artifact.download",
                result=f"{miner_id}:{artifact.digest}",
                request_id=_request_id(request),
                source_ip=(
                    request.client.host
                    if request.client is not None
                    else None
                ),
            )
            return FileResponse(
                artifact.path,
                media_type="application/octet-stream",
                filename=artifact.asset_name,
                headers={
                    "ETag": f'"{artifact.digest}"',
                    "X-GOST-Asset-SHA256": artifact.digest,
                    "Cache-Control": "private, max-age=31536000, immutable",
                },
            )

        @gateway_router.get("/gateway/me", tags=["gateway"])
        def gateway_me(request: Request) -> JSONResponse:
            user = _gateway_user_record(request)
            principal: AuthPrincipal = request.state.principal
            return _ok(
                request,
                {
                    "issuer": user.issuer,
                    "subject": user.subject,
                    "display_name": user.display_name,
                    "roles": user.roles,
                    "identity": principal.identity,
                    "method": principal.method,
                },
            )

        @gateway_router.get("/gateway/nodes", tags=["gateway"])
        def gateway_nodes(request: Request) -> JSONResponse:
            _gateway_user_record(request)
            store = _state(request).gateway_store
            assert store is not None
            return _ok(
                request,
                [node.to_dict() for node in store.list_nodes()],
            )

        async def _current_statuses(
            request: Request,
        ) -> tuple[NodeStatusSnapshot, ...]:
            nonlocal gateway_status_client
            state = _state(request)
            owns_client = gateway_status_client is None
            if gateway_status_client is None:
                gateway_status_client = httpx.AsyncClient(
                    timeout=state.settings.timeout,
                    follow_redirects=False,
                )
            try:
                return await _refresh_gateway_statuses(
                    state,
                    gateway_status_client,
                )
            finally:
                if owns_client:
                    await gateway_status_client.aclose()
                    gateway_status_client = None

        @gateway_router.get(
            "/gateway/miner-statuses",
            tags=["gateway"],
        )
        async def gateway_miner_statuses(request: Request) -> JSONResponse:
            _gateway_user_record(request)
            store = _state(request).gateway_store
            assert store is not None
            snapshots = await _current_statuses(request)
            return _ok(
                request,
                {
                    "queried_at": datetime.now(UTC).isoformat(),
                    "nodes": _status_response_data(store, snapshots),
                },
            )

        @gateway_router.get("/auth/verified-ips", tags=["gateway"])
        def verified_node_ips(request: Request) -> JSONResponse:
            _gateway_user_record(request)
            state = _state(request)
            store = state.gateway_store
            assert store is not None
            active_nodes = [
                node
                for node in store.list_nodes()
                if node.status == "active" and node.revoked_at is None
            ]
            node_entries: list[dict[str, Any]] = []
            all_ips: set[str] = set()
            for node in active_nodes:
                parsed = urlsplit(node.endpoint)
                ips = _verified_node_ips(node)
                all_ips.update(ips)
                node_entries.append(
                    {
                        "node_id": node.id,
                        "name": node.name,
                        "endpoint": node.endpoint,
                        "host": parsed.hostname,
                        "port": parsed.port,
                        "ips": list(ips),
                    }
                )
            return _ok(
                request,
                {
                    "verified_ips": sorted(
                        all_ips,
                        key=lambda value: (
                            ipaddress.ip_address(value).version,
                            int(ipaddress.ip_address(value)),
                        ),
                    ),
                    "node_count": len(node_entries),
                    "nodes": node_entries,
                    "allowed_node_hosts": list(
                        state.settings.gateway_allowed_node_hosts
                    ),
                },
            )

        @gateway_router.post(
            "/gateway/enrollment-codes",
            tags=["gateway"],
        )
        def create_enrollment_code(
            request: Request,
            body: EnrollmentCodeRequest | None = None,
        ) -> JSONResponse:
            user = _gateway_user_record(request)
            store = _state(request).gateway_store
            assert store is not None
            selected = body or EnrollmentCodeRequest()
            code, expires_at = store.issue_enrollment_code(
                user.id,
                lifetime_seconds=selected.lifetime_seconds,
            )
            store.record_audit(
                actor_identity=f"{user.issuer}|{user.subject}",
                node_id=None,
                action="enrollment-code.create",
                result="success",
                request_id=_request_id(request),
                source_ip=(
                    request.client.host
                    if request.client is not None
                    else None
                ),
            )
            return _ok(
                request,
                {
                    "code": code,
                    "expires_at": expires_at.isoformat(),
                },
                status_code=201,
            )

        @gateway_router.delete(
            "/gateway/nodes/{node_id}",
            tags=["gateway"],
        )
        def revoke_gateway_node(
            request: Request,
            node_id: str,
        ) -> JSONResponse:
            user = _gateway_user_record(request)
            store = _state(request).gateway_store
            assert store is not None
            try:
                node = store.revoke_node(node_id)
            except NodeNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            store.record_audit(
                actor_identity=f"{user.issuer}|{user.subject}",
                node_id=node_id,
                action="node.revoke",
                result="success",
                request_id=_request_id(request),
                source_ip=(
                    request.client.host
                    if request.client is not None
                    else None
                ),
            )
            return _ok(request, node.to_dict())

        @gateway_router.api_route(
            "/gateway/nodes/{node_id}/proxy/{path:path}",
            methods=["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"],
            tags=["gateway"],
        )
        async def proxy_node_request(
            request: Request,
            node_id: str,
            path: str,
        ) -> Response:
            state = _state(request)
            store = state.gateway_store
            assert store is not None
            try:
                node = store.get_node(node_id)
            except NodeNotFound as exc:
                raise HTTPException(status_code=404, detail=str(exc)) from exc
            if node.status != "active" or node.revoked_at is not None:
                raise HTTPException(status_code=409, detail="node is revoked")
            relative_path = path.lstrip("/")
            if not relative_path or any(
                segment == ".." for segment in relative_path.split("/")
            ):
                raise HTTPException(
                    status_code=400,
                    detail="invalid node API path",
                )
            node_target = f"/api/v1/{relative_path}"
            if request.url.query:
                node_target = f"{node_target}?{request.url.query}"
            body = await request.body()
            principal: AuthPrincipal = request.state.principal
            signed = sign_request(
                secret=derive_node_signing_key(
                    state.settings.gateway_signing_key or "",
                    node.id,
                ),
                method=request.method,
                target=node_target,
                body=body,
                node_id=node.id,
                user_identity=principal.identity,
            )
            upstream_headers: dict[str, str] = {
                "User-Agent": "gost-thread-gateway",
            }
            for name in ("content-type", "accept"):
                value = request.headers.get(name)
                if value:
                    upstream_headers[name] = value
            upstream_headers.update(signed.headers)
            url = f"{node.endpoint.rstrip('/')}{node_target}"
            owns_client = gateway_http_client is None
            client = gateway_http_client or httpx.AsyncClient(
                timeout=state.settings.timeout,
                follow_redirects=False,
            )
            try:
                upstream = await client.request(
                    request.method,
                    url,
                    headers=upstream_headers,
                    content=body,
                )
            except httpx.HTTPError as exc:
                store.record_audit(
                    actor_identity=principal.identity,
                    node_id=node.id,
                    action=f"proxy.{request.method.lower()}",
                    result="gateway-error",
                    request_id=_request_id(request),
                    source_ip=(
                        request.client.host
                        if request.client is not None
                        else None
                    ),
                )
                return _error(
                    request,
                    status_code=502,
                    error_type="GatewayUpstreamError",
                    message=str(exc),
                )
            finally:
                if owns_client:
                    await client.aclose()
            store.touch_node(node.id)
            store.record_audit(
                actor_identity=principal.identity,
                node_id=node.id,
                action=f"proxy.{request.method.lower()}",
                result=f"http-{upstream.status_code}",
                request_id=_request_id(request),
                source_ip=(
                    request.client.host
                    if request.client is not None
                    else None
                ),
            )
            propagated = {
                name: value
                for name, value in upstream.headers.items()
                if name.lower()
                in {
                    "content-type",
                    "content-disposition",
                    "cache-control",
                    "etag",
                    "last-modified",
                }
            }
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers=propagated,
            )

        async def _miner_command(
            request: Request,
            node_id: str,
            command: str,
        ) -> Response:
            state = _state(request)
            response = await proxy_node_request(
                request,
                node_id,
                f"miners/{command}",
            )
            if response.status_code < 400:
                store = state.gateway_store
                assert store is not None
                node = store.get_node(node_id)
                client = gateway_status_client or httpx.AsyncClient(
                    timeout=state.settings.timeout,
                    follow_redirects=False,
                )
                try:
                    await _refresh_node_status(
                        _state(request),
                        client,
                        node,
                        actor_identity=request.state.principal.identity,
                    )
                finally:
                    if gateway_status_client is None:
                        await client.aclose()
            return response

        @gateway_router.post(
            "/gateway/nodes/{node_id}/miners/start",
            tags=["gateway"],
        )
        async def gateway_start_miner(
            request: Request,
            node_id: str,
        ) -> Response:
            _gateway_user_record(request)
            return await _miner_command(request, node_id, "start")

        @gateway_router.post(
            "/gateway/nodes/{node_id}/miners/stop",
            tags=["gateway"],
        )
        async def gateway_stop_miner(
            request: Request,
            node_id: str,
        ) -> Response:
            _gateway_user_record(request)
            return await _miner_command(request, node_id, "stop")

        @gateway_router.post(
            "/gateway/nodes/{node_id}/miners/restart",
            tags=["gateway"],
        )
        async def gateway_restart_miner(
            request: Request,
            node_id: str,
        ) -> Response:
            _gateway_user_record(request)
            return await _miner_command(request, node_id, "restart")

        @gateway_router.get(
            "/gateway/nodes/{node_id}/status",
            tags=["gateway"],
        )
        async def gateway_node_status(
            request: Request,
            node_id: str,
        ) -> JSONResponse:
            _gateway_user_record(request)
            state = _state(request)
            store = state.gateway_store
            assert store is not None
            node = store.get_node(node_id)
            if node.status != "active" or node.revoked_at is not None:
                raise HTTPException(status_code=409, detail="node is revoked")
            client = gateway_status_client or httpx.AsyncClient(
                timeout=state.settings.timeout,
                follow_redirects=False,
            )
            try:
                snapshot = await _refresh_node_status(
                    state,
                    client,
                    node,
                    actor_identity=request.state.principal.identity,
                )
            finally:
                if gateway_status_client is None:
                    await client.aclose()
            return _ok(
                request,
                _status_response_data(store, (snapshot,))[0],
            )

    router = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(_authenticate_backend)],
    )

    @router.get("/health", tags=["health"])
    def readiness(request: Request) -> JSONResponse:
        status = _state(request).service.status()
        data = status.to_dict()
        if status.mining_running:
            return _ok(request, data)
        return _error(
            request,
            status_code=503,
            error_type="MiningNotRunning",
            message="GOST client or miner service is not running",
            data=data,
        )

    @router.get("/status", tags=["status"])
    def status(
        request: Request,
        service: Annotated[list[str] | None, Query()] = None,
    ) -> JSONResponse:
        result = _state(request).service.status(service)
        return _ok(request, result.to_dict())

    @router.get("/diagnostics/nvidia-smi", tags=["diagnostics"])
    def nvidia_smi(
        request: Request,
        arg: Annotated[list[str] | None, Query()] = None,
    ) -> JSONResponse:
        result = _state(request).service.nvidia_smi(arg or [])
        return _diagnostic_response(request, result)

    @router.get("/diagnostics/miner-journal", tags=["diagnostics"])
    def miner_journal(
        request: Request,
        unit: str = "pearl-miner",
        lines: Annotated[int, Query(ge=1, le=10_000)] = 100,
    ) -> JSONResponse:
        result = _state(request).service.miner_journal(
            unit=unit,
            lines=lines,
        )
        return _diagnostic_response(request, result)

    @router.get("/profiles", tags=["profiles"])
    def list_profiles(request: Request) -> JSONResponse:
        profiles = _state(request).service.list_profiles()
        return _ok(request, [profile.to_dict() for profile in profiles])

    @router.get("/profiles/validate", tags=["profiles"])
    def validate_profiles(request: Request) -> JSONResponse:
        result = _state(request).service.validate_profiles()
        return _ok(request, result.to_dict())

    @router.get("/profiles/{pool}", tags=["profiles"])
    def show_profile(request: Request, pool: str) -> JSONResponse:
        profile = _state(request).service.get_profile(pool)
        return _ok(request, profile.to_dict())

    @router.post("/profiles/{pool}/activate", tags=["profiles"])
    def activate_profile(
        request: Request,
        pool: str,
        body: ProfileActivationRequest | None = None,
    ) -> JSONResponse:
        selected = body or ProfileActivationRequest()
        state = _state(request)
        with _mutation(state):
            result = state.service.activate_profile(
                pool,
                miner=selected.miner,
                miner_args=selected.miner_args,
                restart_services=selected.restart_services,
            )
        return _ok(request, result)

    @router.get("/miners", tags=["miners"])
    def miner_status(
        request: Request,
        miner_id: Annotated[list[str] | None, Query()] = None,
    ) -> JSONResponse:
        result = _state(request).service.miner_status(miner_id)
        return _ok(request, result)

    @router.post("/miners/install", tags=["miners"])
    def install_miners(
        request: Request,
        body: MinerBatchRequest | None = None,
    ) -> JSONResponse:
        selected = body or MinerBatchRequest()
        state = _state(request)
        with _mutation(state):
            results = state.service.install_miners(
                selected.miner_ids,
                update=selected.update,
            )
        data = [result.to_dict() for result in results]
        if all(result.succeeded for result in results):
            return _ok(request, data)
        return _error(
            request,
            status_code=502,
            error_type="MinerInstallFailed",
            message="one or more miners failed to install or update",
            data=data,
        )

    @router.post("/miners/update", tags=["miners"])
    def update_miners(
        request: Request,
        body: MinerBatchRequest | None = None,
    ) -> JSONResponse:
        selected = body or MinerBatchRequest()
        state = _state(request)
        with _mutation(state):
            results = state.service.install_miners(
                selected.miner_ids,
                update=True,
            )
        data = [result.to_dict() for result in results]
        if all(result.succeeded for result in results):
            return _ok(request, data)
        return _error(
            request,
            status_code=502,
            error_type="MinerUpdateFailed",
            message="one or more miners failed to update",
            data=data,
        )

    @router.post("/miners/start", tags=["miners"])
    def start_miner(
        request: Request,
        body: MinerLifecycleRequest | None = None,
    ) -> JSONResponse:
        selected = body or MinerLifecycleRequest()
        state = _state(request)
        with _mutation(state):
            result = state.service.start_miner(
                pool=selected.pool,
                miner=selected.miner,
                miner_args=selected.miner_args,
            )
        return _operation_response(request, result)

    @router.post("/miners/stop", tags=["miners"])
    def stop_miner(request: Request) -> JSONResponse:
        state = _state(request)
        with _mutation(state):
            result = state.service.stop_miner()
        return _operation_response(request, result)

    @router.post("/miners/restart", tags=["miners"])
    def restart_miner(
        request: Request,
        body: MinerLifecycleRequest | None = None,
    ) -> JSONResponse:
        selected = body or MinerLifecycleRequest()
        state = _state(request)
        with _mutation(state):
            result = state.service.restart_miner(
                pool=selected.pool,
                miner=selected.miner,
                miner_args=selected.miner_args,
            )
        return _operation_response(request, result)

    @router.get("/services", tags=["services"])
    def services_status(request: Request) -> JSONResponse:
        status = _state(request).service.services_status()
        return _ok(request, status.to_dict())

    @router.post("/services/install", tags=["services"])
    def install_services(
        request: Request,
        body: ServiceInstallRequest | None = None,
    ) -> JSONResponse:
        selected = body or ServiceInstallRequest()
        state = _state(request)
        with _mutation(state):
            result = state.service.install_services(
                role=selected.role.value,
                no_systemd=selected.no_systemd,
            )
        return _ok(request, result)

    @router.post("/services/{service_name}/{action}", tags=["services"])
    def service_action(
        request: Request,
        service_name: str,
        action: ServiceActionName,
    ) -> JSONResponse:
        state = _state(request)
        with _mutation(state):
            results = state.service.manage_service(
                service_name,
                action.value,
            )
        data = [result.to_dict() for result in results]
        if all(result.succeeded for result in results):
            return _ok(request, data)
        return _error(
            request,
            status_code=502,
            error_type="ServiceActionFailed",
            message="one or more service actions failed",
            data=data,
        )

    if selected_settings.role is APIRole.GATEWAY:
        app.include_router(miner_artifact_router)
        app.include_router(gateway_router)
    app.include_router(router)
    return app
