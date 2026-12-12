"""Start, stop, and restart one systemd service without a shell.

The GOST server and client do not need the miner-specific readiness logic in
``baseapi_start_miners``. This module keeps their service actions structured so
the local CLI and a future HTTP adapter can share the same implementation.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from gost_thread.base_apis.baseapi_service_control import (
    DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    BaseApiMinerServiceControl,
    CommandResult,
    CommandRunner,
    ServiceStatusProvider,
    validate_service_name,
)
from gost_thread.base_apis.baseapi_status import ServiceStatus


class ServiceAction(StrEnum):
    """Supported systemd service actions."""

    START = "start"
    STOP = "stop"
    RESTART = "restart"

    @classmethod
    def parse(cls, value: str | ServiceAction) -> ServiceAction:
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            choices = ", ".join(item.value for item in cls)
            raise ValueError(
                f"Invalid service action {value!r}; expected one of: {choices}"
            ) from exc


@dataclass(frozen=True, slots=True)
class ServiceActionResult:
    """JSON-serializable result of one service action."""

    action: ServiceAction
    service: str
    command_result: CommandResult
    service_status: ServiceStatus
    message: str = ""
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        if not self.command_result.succeeded or self.service_status.query_error:
            return False
        if self.action is ServiceAction.STOP:
            return not self.service_status.is_active
        return self.service_status.is_running

    def to_dict(self) -> dict[str, Any]:
        return {
            "action": self.action.value,
            "service": self.service,
            "command": list(self.command_result.arguments),
            "command_returncode": self.command_result.returncode,
            "command_stdout": self.command_result.stdout,
            "command_stderr": self.command_result.stderr,
            "service_status": self.service_status.to_dict(),
            "message": self.message,
            "error": self.error,
            "succeeded": self.succeeded,
        }


class BaseApiManageServices(BaseApiMinerServiceControl):
    """Manage a systemd unit while preserving the project privilege policy."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)

    def manage(
        self,
        service_name: str,
        action: str | ServiceAction,
    ) -> ServiceActionResult:
        """Run one start, stop, or restart action and query the final state."""

        selected_service = validate_service_name(service_name)
        selected_action = ServiceAction.parse(action)
        result = self.run_systemctl(selected_action.value, selected_service)
        status = self.get_service_status(selected_service)
        response = ServiceActionResult(
            action=selected_action,
            service=selected_service,
            command_result=result,
            service_status=status,
            message={
                ServiceAction.START: f"Started {selected_service}",
                ServiceAction.STOP: f"Stopped {selected_service}",
                ServiceAction.RESTART: f"Restarted {selected_service}",
            }[selected_action],
        )
        if response.succeeded:
            return response

        errors: list[str] = []
        if not result.succeeded:
            errors.append(result.error_message or "systemctl failed")
        if status.query_error:
            errors.append(status.query_error)
        if selected_action is ServiceAction.STOP:
            if status.is_active:
                errors.append(
                    f"{selected_service} is still "
                    f"{status.active_state}/{status.sub_state}"
                )
        elif not status.is_running:
            errors.append(
                f"{selected_service} is "
                f"{status.active_state}/{status.sub_state}"
            )
        return ServiceActionResult(
            action=selected_action,
            service=selected_service,
            command_result=result,
            service_status=status,
            message=f"Unable to {selected_action.value} {selected_service}",
            error="; ".join(errors) or "service did not reach the expected state",
        )


def manage_service(
    service_name: str,
    action: str | ServiceAction,
    *,
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
) -> ServiceActionResult:
    """Manage one service through the native Python API."""

    return BaseApiManageServices(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        timeout=timeout,
        command_runner=command_runner,
        status_provider=status_provider,
    ).manage(service_name, action)
