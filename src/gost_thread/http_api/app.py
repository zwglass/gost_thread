"""FastAPI application for remote GOST Thread management."""

from __future__ import annotations

import secrets
import threading
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated, Any, Iterator
from uuid import uuid4

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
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
from gost_thread.http_api.models import (
    ApiEnvelope,
    ApiError,
    MinerBatchRequest,
    MinerLifecycleRequest,
    ProfileActivationRequest,
    ServiceActionName,
    ServiceInstallRequest,
)
from gost_thread.http_api.service import HTTPAPIService
from gost_thread.http_api.settings import APISettings


class OperationBusyError(RuntimeError):
    """Raised when another mutating HTTP request is still running."""


@dataclass(slots=True)
class APIState:
    """Mutable process state shared by request handlers."""

    settings: APISettings
    service: HTTPAPIService
    operation_lock: threading.Lock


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


def _require_token(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = _state(request).settings.api_token
    if expected is None:
        return
    if authorization is None or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=401,
            detail="missing bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )
    supplied = authorization.removeprefix("Bearer ").strip()
    if not secrets.compare_digest(supplied, expected):
        raise HTTPException(
            status_code=401,
            detail="invalid bearer token",
            headers={"WWW-Authenticate": "Bearer"},
        )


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


def create_app(
    settings: APISettings | None = None,
    *,
    service: HTTPAPIService | None = None,
) -> FastAPI:
    """Create one FastAPI application with explicit or environment settings."""

    selected_settings = settings or APISettings.from_environment()
    selected_service = service or HTTPAPIService(selected_settings)
    app = FastAPI(
        title="GOST Thread API",
        version=__version__,
        description=(
            "Local-first management API for GOST relay, Pearl miners, "
            "profiles, diagnostics, and systemd services."
        ),
    )
    app.state.api = APIState(
        settings=selected_settings,
        service=selected_service,
        operation_lock=threading.Lock(),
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
        return _ok(
            request,
            {
                "status": "alive",
                "version": __version__,
                "time": datetime.now(UTC).isoformat(),
            },
        )

    router = APIRouter(
        prefix="/api/v1",
        dependencies=[Depends(_require_token)],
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

    app.include_router(router)
    return app


app = create_app()
