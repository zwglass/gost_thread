"""Shared systemd helpers for Pearl miner start and stop APIs.

The legacy start and stop scripts use ``systemctl cat`` for presence checks and
``systemctl show`` for structured state.  This module keeps that split while
avoiding shell execution, so service names and miner arguments remain literal
argv values.
"""

from __future__ import annotations

import os
import re
import shlex
import socket
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Final, Protocol
from urllib.parse import urlparse

from gost_thread.base_apis.baseapi_status import (
    GOST_CLIENT_SERVICE,
    MINER_SERVICE,
    ServiceStatus,
    query_service_status,
)

DEFAULT_CONFIG_DIR: Final = Path("/etc/gost-thread")
DEFAULT_MINER_ENV_FILE_NAME: Final = "miner.env"
DEFAULT_TIMEOUT_SECONDS: Final = 5.0
DEFAULT_CLIENT_READY_ATTEMPTS: Final = 10
DEFAULT_CLIENT_READY_DELAY_SECONDS: Final = 1.0
DEFAULT_TCP_PROBE_TIMEOUT_SECONDS: Final = 1.0

_SERVICE_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*$")
_IDENTIFIER_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_ENV_ASSIGNMENT_RE: Final = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$")


class CommandRunner(Protocol):
    """Callable used to execute one command without a shell."""

    def __call__(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute ``arguments`` and return its completed process."""


class ServiceStatusProvider(Protocol):
    """Callable used to query one systemd unit."""

    def __call__(self, service_name: str) -> ServiceStatus:
        """Return the current status for ``service_name``."""


TcpProbe = Callable[[str, int], bool]
SleepFunction = Callable[[float], None]


@dataclass(frozen=True, slots=True)
class CommandResult:
    """Captured result of one service-control command."""

    arguments: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0

    @property
    def error_message(self) -> str | None:
        if self.succeeded:
            return None
        detail = self.stderr.strip() or self.stdout.strip()
        if detail:
            return detail
        return f"command exited with status {self.returncode}"


class MinerServiceControlError(RuntimeError):
    """Base error for invalid service-control configuration or arguments."""


class InvalidMinerServiceArgumentError(
    MinerServiceControlError,
    ValueError,
):
    """Raised when a service name, profile, or miner argument is invalid."""


def _default_command_runner(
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


def _default_tcp_probe(
    host: str,
    port: int,
    *,
    timeout: float,
) -> bool:
    try:
        with socket.create_connection(
            (host, port),
            timeout=timeout,
        ):
            return True
    except OSError:
        return False


def _systemctl_arguments(
    command: str | Sequence[str] | None,
) -> tuple[str, ...]:
    if command is None:
        configured = os.environ.get("GOST_THREAD_SYSTEMCTL", "systemctl")
        parts = shlex.split(configured)
    elif isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = list(command)

    if not parts or not all(part for part in parts):
        raise InvalidMinerServiceArgumentError(
            "systemctl command must not be empty"
        )
    return tuple(parts)


def _default_use_sudo() -> bool:
    return os.environ.get("GOST_THREAD_USE_SUDO", "1") == "1"


def _default_miner_env_file() -> Path:
    config_dir = Path(
        os.environ.get("GOST_THREAD_CONFIG_DIR", str(DEFAULT_CONFIG_DIR))
    )
    return config_dir / DEFAULT_MINER_ENV_FILE_NAME


def validate_service_name(service_name: str) -> str:
    """Validate and return a systemd unit name."""

    if not service_name or _SERVICE_NAME_RE.fullmatch(service_name) is None:
        raise InvalidMinerServiceArgumentError(
            f"Invalid systemd service name: {service_name!r}"
        )
    return service_name


def validate_identifier(label: str, value: str) -> str:
    """Validate a pool or miner identifier accepted by switch_profile."""

    if not value or _IDENTIFIER_RE.fullmatch(value) is None:
        raise InvalidMinerServiceArgumentError(
            f"Invalid {label} name: {value!r}"
        )
    return value


def read_env_value(path: Path, key: str) -> str:
    """Read the last literal assignment of ``key`` from an env-style file."""

    try:
        content = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise MinerServiceControlError(
            f"Miner runtime config not found: {path}"
        ) from exc
    except OSError as exc:
        raise MinerServiceControlError(
            f"Unable to read miner runtime config {path}: {exc}"
        ) from exc

    value: str | None = None
    for line in content.splitlines():
        match = _ENV_ASSIGNMENT_RE.fullmatch(line)
        if match is not None and match.group(1) == key:
            value = match.group(2)

    if value is None:
        raise MinerServiceControlError(
            f"Missing {key} in miner runtime config: {path}"
        )
    return _unquote_env_value(value)


def _unquote_env_value(value: str) -> str:
    if not value:
        return ""
    try:
        parts = shlex.split(value, comments=False, posix=True)
    except ValueError as exc:
        raise MinerServiceControlError(
            f"Invalid quoted environment value: {value!r}"
        ) from exc
    if len(parts) > 1:
        raise MinerServiceControlError(
            f"Environment value must contain exactly one word: {value!r}"
        )
    return parts[0] if parts else ""


def parse_pool_address(pool: str) -> tuple[str, int]:
    """Return the host and port from a miner pool address."""

    normalized = pool.strip()
    if not normalized:
        raise MinerServiceControlError("MINER_POOL is empty")
    if "://" not in normalized:
        normalized = f"tcp://{normalized}"

    parsed = urlparse(normalized)
    try:
        port = parsed.port
    except ValueError as exc:
        raise MinerServiceControlError(
            f"Invalid MINER_POOL port: {pool!r}"
        ) from exc
    if not parsed.hostname or port is None:
        raise MinerServiceControlError(
            f"Invalid MINER_POOL address: {pool!r}"
        )
    return parsed.hostname, port


class BaseApiMinerServiceControl:
    """Common dependency-injected adapter for Pearl miner service control."""

    def __init__(
        self,
        *,
        systemctl_command: str | Sequence[str] | None = None,
        use_sudo: bool | None = None,
        service_name: str = MINER_SERVICE,
        client_service_name: str = GOST_CLIENT_SERVICE,
        miner_env_file: str | os.PathLike[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        client_ready_attempts: int = DEFAULT_CLIENT_READY_ATTEMPTS,
        client_ready_delay: float = DEFAULT_CLIENT_READY_DELAY_SECONDS,
        tcp_probe_timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
        command_runner: CommandRunner | None = None,
        status_provider: ServiceStatusProvider | None = None,
        tcp_probe: TcpProbe | None = None,
        sleep: SleepFunction | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if client_ready_attempts < 1:
            raise ValueError("client_ready_attempts must be at least one")
        if client_ready_delay < 0:
            raise ValueError("client_ready_delay must not be negative")
        if tcp_probe_timeout <= 0:
            raise ValueError("tcp_probe_timeout must be greater than zero")

        self.systemctl_command = _systemctl_arguments(systemctl_command)
        self.use_sudo = _default_use_sudo() if use_sudo is None else use_sudo
        self.service_name = validate_service_name(service_name)
        self.client_service_name = validate_service_name(client_service_name)
        self.miner_env_file = Path(
            miner_env_file
            if miner_env_file is not None
            else _default_miner_env_file()
        )
        self.timeout = timeout
        self.client_ready_attempts = client_ready_attempts
        self.client_ready_delay = client_ready_delay
        self.tcp_probe_timeout = tcp_probe_timeout
        self._command_runner = command_runner or _default_command_runner
        self._status_provider = status_provider or self._query_status
        self._tcp_probe = tcp_probe or (
            lambda host, port: _default_tcp_probe(
                host,
                port,
                timeout=self.tcp_probe_timeout,
            )
        )
        self._sleep = sleep or _default_sleep

    @property
    def service_arguments(self) -> tuple[str, ...]:
        """Return the systemctl command including optional sudo."""

        if self.use_sudo:
            return ("sudo", *self.systemctl_command)
        return self.systemctl_command

    def run_command(
        self,
        arguments: Sequence[str],
        *,
        env: Mapping[str, str] | None = None,
    ) -> CommandResult:
        """Execute one command and convert expected process errors to results."""

        argv = tuple(str(argument) for argument in arguments)
        try:
            completed = self._command_runner(
                argv,
                timeout=self.timeout,
                env=env,
            )
        except FileNotFoundError:
            return CommandResult(
                arguments=argv,
                returncode=127,
                stderr=f"command not found: {argv[0]}",
            )
        except PermissionError:
            return CommandResult(
                arguments=argv,
                returncode=126,
                stderr=f"permission denied while running: {argv[0]}",
            )
        except subprocess.TimeoutExpired:
            return CommandResult(
                arguments=argv,
                returncode=124,
                stderr=f"command timed out after {self.timeout:g} seconds",
            )
        except OSError as exc:
            return CommandResult(
                arguments=argv,
                returncode=125,
                stderr=f"unable to run {argv[0]}: {exc}",
            )

        return CommandResult(
            arguments=argv,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )

    def run_systemctl(self, *arguments: str) -> CommandResult:
        """Run ``systemctl`` with the configured privilege policy."""

        return self.run_command((*self.service_arguments, *arguments))

    def service_exists(self, service_name: str) -> bool:
        """Use ``systemctl cat`` to check whether a unit is installed."""

        validate_service_name(service_name)
        result = self.run_command(
            (*self.systemctl_command, "cat", service_name)
        )
        return result.succeeded

    def get_service_status(self, service_name: str) -> ServiceStatus:
        """Query one unit through the configured structured status provider."""

        return self._status_provider(validate_service_name(service_name))

    def restart_client(self) -> tuple[CommandResult, CommandResult]:
        """Restart the GOST client and return stop/start command results."""

        stopped = self.run_systemctl("stop", self.client_service_name)
        started = self.run_systemctl("start", self.client_service_name)
        return stopped, started

    def client_is_ready(self) -> tuple[bool, str | None]:
        """Return whether the client is active and its miner pool is reachable."""

        if not self.service_exists(self.client_service_name):
            return False, f"{self.client_service_name} is not installed"

        status = self.get_service_status(self.client_service_name)
        if status.query_error:
            return False, status.query_error
        if not status.is_active:
            return (
                False,
                f"{self.client_service_name} is not active "
                f"({status.active_state}/{status.sub_state})",
            )

        try:
            pool = read_env_value(self.miner_env_file, "MINER_POOL")
            host, port = parse_pool_address(pool)
        except MinerServiceControlError as exc:
            return False, str(exc)

        for attempt in range(1, self.client_ready_attempts + 1):
            if self._tcp_probe(host, port):
                return True, None
            if attempt < self.client_ready_attempts:
                self._sleep(self.client_ready_delay)

        return (
            False,
            (
                f"{host}:{port} is not ready after "
                f"{self.client_ready_attempts} attempts"
            ),
        )

    def _query_status(self, service_name: str) -> ServiceStatus:
        return query_service_status(
            service_name,
            systemctl_command=self.systemctl_command,
            timeout=self.timeout,
        )


def _default_sleep(seconds: float) -> None:
    import time

    time.sleep(seconds)
