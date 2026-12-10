"""Query the current GOST tunnel and Pearl miner service status.

The legacy ``scripts/status.sh`` prints ``systemctl status`` output for the
three systemd units used by GOST Thread.  This module exposes the same state
as structured data so it can be used by a CLI, HTTP API, or other Python
callers without parsing human-readable systemctl output.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Final

GOST_SERVER_SERVICE: Final = "gost-server.service"
GOST_CLIENT_SERVICE: Final = "gost-client.service"
MINER_SERVICE: Final = "pearl-miner.service"
DEFAULT_SERVICE_NAMES: Final = (
    GOST_SERVER_SERVICE,
    GOST_CLIENT_SERVICE,
    MINER_SERVICE,
)

DEFAULT_TIMEOUT_SECONDS: Final = 5.0
_SYSTEMCTL_PROPERTIES: Final = (
    "Id",
    "Description",
    "LoadState",
    "ActiveState",
    "SubState",
    "UnitFileState",
    "MainPID",
    "ExecMainStatus",
    "Result",
    "ActiveEnterTimestamp",
    "InactiveEnterTimestamp",
)
_SERVICE_NAME_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*$")


@dataclass(frozen=True, slots=True)
class ServiceStatus:
    """A snapshot of one systemd service."""

    name: str
    description: str | None = None
    load_state: str = "unknown"
    active_state: str = "unknown"
    sub_state: str = "unknown"
    unit_file_state: str | None = None
    main_pid: int | None = None
    exit_code: int | None = None
    result: str | None = None
    active_enter_timestamp: str | None = None
    inactive_enter_timestamp: str | None = None
    query_error: str | None = None

    @property
    def is_active(self) -> bool:
        """Return whether systemd reports the unit as active."""

        return self.active_state == "active"

    @property
    def is_running(self) -> bool:
        """Alias for callers that expose a service as a running boolean."""

        return self.is_active and self.sub_state not in {"dead", "failed"}

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable service snapshot."""

        return {
            "name": self.name,
            "description": self.description,
            "load_state": self.load_state,
            "active_state": self.active_state,
            "sub_state": self.sub_state,
            "unit_file_state": self.unit_file_state,
            "main_pid": self.main_pid,
            "exit_code": self.exit_code,
            "result": self.result,
            "active_enter_timestamp": self.active_enter_timestamp,
            "inactive_enter_timestamp": self.inactive_enter_timestamp,
            "is_active": self.is_active,
            "is_running": self.is_running,
            "query_error": self.query_error,
        }


@dataclass(frozen=True, slots=True)
class MiningStatus:
    """Combined status of the GOST tunnel and miner services."""

    services: tuple[ServiceStatus, ...]
    queried_at: datetime
    node_id: str | None = None
    active_pool: str | None = None
    active_miner: str | None = None

    def service(self, name: str) -> ServiceStatus | None:
        """Return one queried service by name."""

        return next(
            (service for service in self.services if service.name == name),
            None,
        )

    @property
    def miner(self) -> ServiceStatus | None:
        return self.service(MINER_SERVICE)

    @property
    def gost_client(self) -> ServiceStatus | None:
        return self.service(GOST_CLIENT_SERVICE)

    @property
    def gost_server(self) -> ServiceStatus | None:
        return self.service(GOST_SERVER_SERVICE)

    @property
    def miner_running(self) -> bool:
        return self.miner is not None and self.miner.is_running

    @property
    def gost_client_running(self) -> bool:
        return self.gost_client is not None and self.gost_client.is_running

    @property
    def gost_server_running(self) -> bool:
        return self.gost_server is not None and self.gost_server.is_running

    @property
    def mining_running(self) -> bool:
        """Return whether the mining data path is currently operational."""

        return self.miner_running and self.gost_client_running

    @property
    def all_services_running(self) -> bool:
        """Return whether every service displayed by ``status.sh`` is active."""

        return bool(self.services) and all(
            service.is_running for service in self.services
        )

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable mining status snapshot."""

        return {
            "queried_at": self.queried_at.isoformat(),
            "mining_running": self.mining_running,
            "miner_running": self.miner_running,
            "gost_client_running": self.gost_client_running,
            "gost_server_running": self.gost_server_running,
            "all_services_running": self.all_services_running,
            "services": [service.to_dict() for service in self.services],
            "node_id": self.node_id,
            "active_pool": self.active_pool,
            "active_miner": self.active_miner,
        }


def _systemctl_command(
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
        raise ValueError("systemctl command must not be empty")
    return tuple(parts)


def _parse_systemctl_properties(output: str) -> dict[str, str]:
    properties: dict[str, str] = {}
    for line in output.splitlines():
        key, separator, value = line.partition("=")
        if separator:
            properties[key.strip()] = value.strip()
    return properties


def _optional_text(properties: dict[str, str], key: str) -> str | None:
    value = properties.get(key)
    return value or None


def _optional_int(properties: dict[str, str], key: str) -> int | None:
    value = properties.get(key)
    if value is None or not value.strip():
        return None
    try:
        return int(value)
    except ValueError:
        return None


def _optional_pid(properties: dict[str, str], key: str) -> int | None:
    process_id = _optional_int(properties, key)
    return process_id if process_id and process_id > 0 else None


def query_service_status(
    service_name: str,
    *,
    systemctl_command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> ServiceStatus:
    """Query one systemd unit without shell execution or sudo escalation."""

    if not service_name or _SERVICE_NAME_RE.fullmatch(service_name) is None:
        raise ValueError("service_name must be a valid systemd unit name")
    if timeout <= 0:
        raise ValueError("timeout must be greater than zero")

    try:
        command = _systemctl_command(systemctl_command)
    except ValueError as exc:
        return ServiceStatus(name=service_name, query_error=str(exc))

    arguments = [
        *command,
        "show",
        service_name,
        "--no-pager",
        *(f"--property={name}" for name in _SYSTEMCTL_PROPERTIES),
    ]
    environment = os.environ.copy()
    environment.setdefault("LC_ALL", "C")

    try:
        completed = subprocess.run(
            arguments,
            check=False,
            capture_output=True,
            text=True,
            timeout=timeout,
            env=environment,
        )
    except FileNotFoundError:
        return ServiceStatus(
            name=service_name,
            query_error=f"systemctl command not found: {command[0]}",
        )
    except PermissionError:
        return ServiceStatus(
            name=service_name,
            query_error=f"permission denied while running: {command[0]}",
        )
    except subprocess.TimeoutExpired:
        return ServiceStatus(
            name=service_name,
            query_error=f"systemctl query timed out after {timeout:g} seconds",
        )
    except OSError as exc:
        return ServiceStatus(
            name=service_name,
            query_error=f"unable to run systemctl: {exc}",
        )

    properties = _parse_systemctl_properties(completed.stdout)
    query_error: str | None = None
    if not properties:
        detail = completed.stderr.strip()
        if not detail:
            detail = f"systemctl exited with status {completed.returncode}"
        query_error = detail

    return ServiceStatus(
        name=properties.get("Id") or service_name,
        description=_optional_text(properties, "Description"),
        load_state=properties.get("LoadState", "unknown"),
        active_state=properties.get("ActiveState", "unknown"),
        sub_state=properties.get("SubState", "unknown"),
        unit_file_state=_optional_text(properties, "UnitFileState"),
        main_pid=_optional_pid(properties, "MainPID"),
        exit_code=_optional_int(properties, "ExecMainStatus"),
        result=_optional_text(properties, "Result"),
        active_enter_timestamp=_optional_text(properties, "ActiveEnterTimestamp"),
        inactive_enter_timestamp=_optional_text(
            properties,
            "InactiveEnterTimestamp",
        ),
        query_error=query_error,
    )


def get_mining_status(
    *,
    service_names: Sequence[str] = DEFAULT_SERVICE_NAMES,
    systemctl_command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
) -> MiningStatus:
    """Query all services used by ``scripts/status.sh``.

    ``mining_running`` requires both the active miner and local GOST client.
    ``all_services_running`` additionally requires the relay server service.
    """

    if not service_names:
        raise ValueError("service_names must contain at least one unit name")

    services = tuple(
        query_service_status(
            name,
            systemctl_command=systemctl_command,
            timeout=timeout,
        )
        for name in service_names
    )
    return MiningStatus(services=services, queried_at=datetime.now(UTC))


class BaseApiStatus:
    """Small adapter for callers that prefer an object-oriented API."""

    def __init__(
        self,
        *,
        service_names: Sequence[str] = DEFAULT_SERVICE_NAMES,
        systemctl_command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> None:
        self.service_names = tuple(service_names)
        self.systemctl_command = systemctl_command
        self.timeout = timeout

    def get_status(self) -> MiningStatus:
        return get_mining_status(
            service_names=self.service_names,
            systemctl_command=self.systemctl_command,
            timeout=self.timeout,
        )

    def get_status_dict(self) -> dict[str, Any]:
        return self.get_status().to_dict()


def format_mining_status(status: MiningStatus) -> str:
    """Format a concise human-readable summary for CLI output."""

    lines = [
        f"Mining: {'running' if status.mining_running else 'stopped'}",
        f"Queried: {status.queried_at.isoformat()}",
    ]
    for service in status.services:
        pid = f", pid={service.main_pid}" if service.main_pid else ""
        error = f", error={service.query_error}" if service.query_error else ""
        lines.append(
            f"{service.name}: {service.active_state}/{service.sub_state}"
            f" (load={service.load_state}{pid}{error})"
        )
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Query current GOST tunnel and Pearl mining service status.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="print the status as JSON",
    )
    parser.add_argument(
        "--systemctl",
        help=(
            "systemctl command to use; defaults to "
            "$GOST_THREAD_SYSTEMCTL or systemctl"
        ),
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_SECONDS,
        help=f"per-service query timeout (default: {DEFAULT_TIMEOUT_SECONDS:g}s)",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the status query as a small command-line utility."""

    args = _build_parser().parse_args(argv)
    status = get_mining_status(
        systemctl_command=args.systemctl,
        timeout=args.timeout,
    )
    if args.json:
        print(json.dumps(status.to_dict(), ensure_ascii=False, indent=2))
    else:
        print(format_mining_status(status))
    return 0 if status.mining_running else 1


if __name__ == "__main__":
    raise SystemExit(main())
