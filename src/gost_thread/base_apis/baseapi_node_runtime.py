"""Node bootstrap enrollment and local FastAPI service lifecycle."""

from __future__ import annotations

import os
import shlex
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any
import httpx

from gost_thread.base_apis.baseapi_service_control import (
    CommandResult,
    CommandRunner,
    ServiceStatusProvider,
    validate_service_name,
)
from gost_thread.base_utils.config_store import ConfigStore
from gost_thread.base_utils.endpoint import (
    normalize_http_url,
    derive_advertised_endpoint,
)
from gost_thread.base_utils.paths import SYSTEM_SYSTEMD_DIR, PathLayout
from gost_thread.config import AppConfig, node_auth_document

GOST_API_SERVICE = "gost-thread-api.service"
GATEWAY_API_SERVICE = "gost-thread-gateway-api.service"
DEFAULT_SYSTEMD_DIR = SYSTEM_SYSTEMD_DIR
DEFAULT_READY_ATTEMPTS = 20
DEFAULT_READY_DELAY_SECONDS = 0.25

HealthProbe = Callable[[str], bool]
SleepFunction = Callable[[float], None]


class NodeRuntimeError(RuntimeError):
    """Raised when node enrollment or API lifecycle preparation fails."""


@dataclass(frozen=True, slots=True)
class NodeEnrollmentResult:
    node_id: str
    gateway_url: str
    node_auth_file: Path
    enrolled: bool


def _normalize_url(value: str, label: str) -> str:
    try:
        return normalize_http_url(value, label)
    except ValueError as exc:
        raise NodeRuntimeError(str(exc)) from exc


def ensure_node_enrollment(
    config: AppConfig,
    *,
    config_dir: str | Path,
    backup_dir: str | Path,
    post: Callable[..., Any] | None = None,
    name: str | None = None,
) -> NodeEnrollmentResult:
    """Create node credentials from the shared key and endpoint in config.toml."""

    selected_config_dir = Path(config_dir).resolve(strict=False)
    current_layout = PathLayout.current()
    node_auth_file = PathLayout(
        scope=current_layout.scope,
        config_dir=selected_config_dir,
        project_dir=current_layout.project_dir,
        systemd_dir=current_layout.systemd_dir,
    ).node_auth_file
    existing_document: dict[str, Any] | None = None
    if node_auth_file.is_file():
        existing_document = ConfigStore(
            config_file=node_auth_file,
            backup_dir=Path(backup_dir),
        ).read()
    enrollment_code = (
        config.api.enrollment.code.strip()
        or config.api.gateway.enrollment_code.strip()
    )
    if existing_document is not None and not enrollment_code:
        return NodeEnrollmentResult(
            node_id=str(existing_document["node_id"]),
            gateway_url=str(existing_document["gateway_url"]),
            node_auth_file=node_auth_file,
            enrolled=False,
        )

    gateway_url = _normalize_url(
        config.api.node.gateway_url
        or config.api.gateway.url,
        "api.node.gateway_url",
    )
    try:
        endpoint = derive_advertised_endpoint(
            listen_host=config.api.node.host,
            port=config.api.node.port,
            tls_enabled=bool(
                config.api.node.ssl_certfile
                and config.api.node.ssl_keyfile
            ),
            advertised_host=config.api.node.advertised_host,
            advertised_endpoint=(
                config.api.node.advertised_endpoint
                or config.api.gateway.advertised_endpoint
            ),
        )
    except ValueError as exc:
        raise NodeRuntimeError(str(exc)) from exc
    if not enrollment_code:
        raise NodeRuntimeError(
            "api.gateway.enrollment_code is empty; obtain the shared "
            "enrollment key from the gateway configuration"
        )

    request_post = post or httpx.post
    ca_bundle = config.api.node.gateway_ca_bundle.strip()
    verify: bool | ssl.SSLContext = True
    if ca_bundle:
        ca_path = Path(ca_bundle).expanduser()
        if not ca_path.is_absolute():
            ca_path = selected_config_dir / ca_path
        try:
            verify = ssl.create_default_context(cafile=str(ca_path))
        except OSError as exc:
            raise NodeRuntimeError(
                f"unable to load api.node.gateway_ca_bundle: {exc}"
            ) from exc
    try:
        response = request_post(
            f"{gateway_url}/api/v1/gateway/enroll",
            json={
                "code": enrollment_code,
                "name": name or socket.gethostname(),
                "endpoint": endpoint,
            },
            timeout=30,
            follow_redirects=False,
            verify=verify,
        )
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        detail = ""
        if "response" in locals():
            try:
                detail = str(
                    response.json().get("error", {}).get("message")
                )
            except ValueError:
                detail = response.text[:500]
        raise NodeRuntimeError(
            f"gateway enrollment failed: {detail or exc}"
        ) from exc
    if not payload.get("ok"):
        error = payload.get("error") or {}
        raise NodeRuntimeError(
            "gateway enrollment failed: "
            f"{error.get('message', 'unknown error')}"
        )
    data = payload["data"]
    node_id = str(data["node_id"])
    signing_key = str(data["node_signing_key"])
    enrolled_gateway_url = _normalize_url(
        str(data.get("gateway_url") or gateway_url),
        "enrolled gateway URL",
    )
    store = ConfigStore(
        config_file=node_auth_file,
        backup_dir=Path(backup_dir),
    )
    if store.exists():
        store.backup()
    store.write(
        node_auth_document(
            gateway_url=enrolled_gateway_url,
            node_id=node_id,
            signing_key=signing_key,
        )
    )
    return NodeEnrollmentResult(
        node_id=node_id,
        gateway_url=enrolled_gateway_url,
        node_auth_file=node_auth_file,
        enrolled=True,
    )


def _command_arguments(
    command: str | Sequence[str] | None,
) -> tuple[str, ...]:
    if command is None:
        configured = os.environ.get("GOST_THREAD_SYSTEMCTL", "systemctl")
        parts = shlex.split(configured)
    elif isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = list(command)
    if not parts or not all(parts):
        raise NodeRuntimeError("systemctl command must not be empty")
    return tuple(parts)


def _default_runner(
    arguments: Sequence[str],
    *,
    timeout: float,
    env: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(arguments),
        check=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        env=None if env is None else dict(env),
    )


def _default_health_probe(url: str) -> bool:
    try:
        response = httpx.get(url, timeout=2, follow_redirects=False)
    except httpx.HTTPError:
        return False
    return response.status_code == 200


class BaseApiNodeRuntime:
    """Install and start the local API before a miner is launched."""

    def __init__(
        self,
        *,
        config_dir: str | Path | None = None,
        config_file: str | Path | None = None,
        project_dir: str | Path | None = None,
        api_host: str,
        api_port: int,
        scope: str | None = None,
        systemd_dir: str | Path | None = None,
        systemctl_command: str | Sequence[str] | None = None,
        use_sudo: bool = False,
        timeout: float = 30.0,
        ready_attempts: int = DEFAULT_READY_ATTEMPTS,
        ready_delay: float = DEFAULT_READY_DELAY_SECONDS,
        command_runner: CommandRunner | None = None,
        status_provider: ServiceStatusProvider | None = None,
        health_probe: HealthProbe | None = None,
        sleep: SleepFunction = time.sleep,
        python_executable: str | Path | None = None,
        service_name: str = GOST_API_SERVICE,
        service_template: str = GOST_API_SERVICE,
        health_scheme: str = "http",
        refresh_service: bool = False,
        layout: PathLayout | None = None,
    ) -> None:
        if ready_attempts < 1:
            raise ValueError("ready_attempts must be at least one")
        if ready_delay < 0:
            raise ValueError("ready_delay must not be negative")
        self.layout = layout or PathLayout.current()
        self.config_dir = Path(
            config_dir or self.layout.config_dir
        ).resolve(strict=False)
        self.config_file = Path(
            config_file
            or self.config_dir / "config.toml"
        ).resolve(strict=False)
        self.project_dir = Path(
            project_dir or self.layout.project_dir
        ).resolve(strict=False)
        self.api_host = api_host.strip()
        self.api_port = api_port
        self.scope = scope or self.layout.scope.value
        self.systemd_dir = Path(
            systemd_dir or self.layout.systemd_dir
        ).resolve(strict=False)
        self.systemctl_command = _command_arguments(systemctl_command)
        self.use_sudo = use_sudo
        self.timeout = timeout
        self.ready_attempts = ready_attempts
        self.ready_delay = ready_delay
        self._runner = command_runner or _default_runner
        self._status_provider = status_provider
        self._health_probe = health_probe or _default_health_probe
        self._sleep = sleep
        self.python_executable = Path(
            python_executable or sys.executable
        ).resolve(strict=False)
        self.service_name = validate_service_name(service_name)
        self.service_template = validate_service_name(service_template)
        if health_scheme not in {"http", "https"}:
            raise ValueError("health_scheme must be http or https")
        self.health_scheme = health_scheme
        self.refresh_service = refresh_service
        self.enabled = False

    @property
    def health_url(self) -> str:
        host = self.api_host
        if host in {"0.0.0.0", "::"}:
            host = "127.0.0.1"
        elif ":" in host and not host.startswith("["):
            host = f"[{host}]"
        return f"{self.health_scheme}://{host}:{self.api_port}/health"

    def _systemctl(self, *arguments: str) -> CommandResult:
        prefix = ("sudo",) if self.use_sudo else ()
        argv = (*prefix, *self.systemctl_command, *arguments)
        try:
            completed = self._runner(
                argv,
                timeout=self.timeout,
                env=None,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            return CommandResult(
                arguments=tuple(argv),
                returncode=125,
                stderr=str(exc),
            )
        return CommandResult(
            arguments=tuple(argv),
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )

    def install_service(self) -> Path:
        template = (
            self.layout.systemd_template_dir / self.service_template
        )
        try:
            content = template.read_text(encoding="utf-8")
        except OSError as exc:
            raise NodeRuntimeError(
                f"unable to read API service template {template}: {exc}"
            ) from exc
        rendered = (
            content.replace("@PYTHON@", str(self.python_executable))
            .replace("@CONFIG_FILE@", str(self.config_file))
        )
        destination = self.systemd_dir / self.service_name
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary: Path | None = None
        try:
            descriptor, temporary_name = tempfile.mkstemp(
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
            )
            temporary = Path(temporary_name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(rendered)
                handle.flush()
                os.fsync(handle.fileno())
                os.fchmod(handle.fileno(), 0o644)
            os.replace(temporary, destination)
        except OSError as exc:
            if temporary is not None:
                temporary.unlink(missing_ok=True)
            raise NodeRuntimeError(
                f"unable to install API service {destination}: {exc}"
            ) from exc
        return destination

    def start_api(self) -> str | None:
        """Ensure, enable, start, and health-check the node API service."""

        if (
            self.refresh_service
            or not (self.systemd_dir / self.service_name).is_file()
        ):
            self.install_service()
            reloaded = self._systemctl("daemon-reload")
            if not reloaded.succeeded:
                return self._error("reload systemd", reloaded)
        enabled = self._systemctl("enable", self.service_name)
        if not enabled.succeeded:
            return self._error(f"enable {self.service_name}", enabled)
        started = self._systemctl("start", self.service_name)
        if not started.succeeded:
            return self._error(f"start {self.service_name}", started)
        if self._status_provider is not None:
            status = self._status_provider(self.service_name)
            if status.query_error:
                return status.query_error
            if not status.is_running:
                return (
                    f"{self.service_name} is "
                    f"{status.active_state}/{status.sub_state}"
                )
        for attempt in range(1, self.ready_attempts + 1):
            if self._health_probe(self.health_url):
                self.enabled = True
                return None
            if attempt < self.ready_attempts:
                self._sleep(self.ready_delay)
        return (
            f"{self.service_name} did not become healthy at "
            f"{self.health_url} after {self.ready_attempts} attempts"
        )

    def stop_api(self) -> str | None:
        """Stop the selected API service without disabling it."""

        stopped = self._systemctl("stop", self.service_name)
        if stopped.succeeded:
            return None
        return self._error(f"stop {self.service_name}", stopped)

    @staticmethod
    def _error(action: str, result: CommandResult) -> str:
        detail = (result.stderr or result.stdout).strip()
        return f"unable to {action}: {detail or result.returncode}"
