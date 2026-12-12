"""Stop and disable the Pearl miner systemd service.

This is the structured Python equivalent of ``scripts/stop_pearl_miners.sh``.
The final ``systemctl show`` state is authoritative, while stop and disable
command failures remain available in the result for diagnostics.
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
)
from gost_thread.base_apis.baseapi_status import ServiceStatus


class MinerStopStatus(StrEnum):
    """Outcome of one Pearl miner stop request."""

    STOPPED = "stopped"
    NOT_INSTALLED = "not-installed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class MinerStopResult:
    """JSON-serializable result of one miner stop request."""

    status: MinerStopStatus
    service: str
    service_status: ServiceStatus | None = None
    miner_enabled: bool | None = None
    message: str = ""
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is MinerStopStatus.STOPPED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "service": self.service,
            "service_status": (
                None
                if self.service_status is None
                else self.service_status.to_dict()
            ),
            "miner_enabled": self.miner_enabled,
            "message": self.message,
            "error": self.error,
            "succeeded": self.succeeded,
        }


class BaseApiStopMiners(BaseApiMinerServiceControl):
    """Stop and disable the configured Pearl miner service."""

    def __init__(
        self,
        *,
        timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)

    def stop_miner(self) -> MinerStopResult:
        """Stop the miner and disable it from starting on boot."""

        if not self.service_exists(self.service_name):
            return MinerStopResult(
                status=MinerStopStatus.NOT_INSTALLED,
                service=self.service_name,
                message=f"{self.service_name} is not installed",
            )

        stop_result = self.run_systemctl("stop", self.service_name)
        disable_result = self.run_systemctl("disable", self.service_name)
        service_status = self.get_service_status(self.service_name)
        miner_enabled = service_status.unit_file_state == "enabled"

        errors = [
            self._command_error(result, fallback)
            for result, fallback in (
                (stop_result, f"Unable to stop {self.service_name}"),
                (disable_result, f"Unable to disable {self.service_name}"),
            )
            if not result.succeeded
        ]
        if service_status.query_error:
            errors.append(service_status.query_error)

        if service_status.is_running:
            errors.append(
                f"{self.service_name} is still "
                f"{service_status.active_state}/{service_status.sub_state}"
            )
            return MinerStopResult(
                status=MinerStopStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                miner_enabled=miner_enabled,
                message=f"{self.service_name} did not stop",
                error="; ".join(errors),
            )

        if errors:
            return MinerStopResult(
                status=MinerStopStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                miner_enabled=miner_enabled,
                message=(
                    f"{self.service_name} is stopped with command errors"
                ),
                error="; ".join(errors),
            )

        return MinerStopResult(
            status=MinerStopStatus.STOPPED,
            service=self.service_name,
            service_status=service_status,
            miner_enabled=miner_enabled,
            message=(
                f"Stopped and disabled {self.service_name}"
                if not miner_enabled
                else f"Stopped {self.service_name}; disable was not confirmed"
            ),
        )

    def stop_miners(self) -> tuple[MinerStopResult, ...]:
        """Return a one-item tuple for symmetry with ``install_miners``."""

        return (self.stop_miner(),)

    @staticmethod
    def _command_error(result: CommandResult, fallback: str) -> str:
        detail = result.error_message
        return f"{fallback}: {detail}" if detail else fallback


def stop_miner(
    *,
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
) -> MinerStopResult:
    """Stop and disable the Pearl miner service."""

    return BaseApiStopMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        timeout=timeout,
        command_runner=command_runner,
        status_provider=status_provider,
    ).stop_miner()


def stop_miners(
    *,
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
) -> tuple[MinerStopResult, ...]:
    """Stop the Pearl miner service and return a result tuple."""

    return BaseApiStopMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        timeout=timeout,
        command_runner=command_runner,
        status_provider=status_provider,
    ).stop_miners()


BaseApiStopPearlMiners = BaseApiStopMiners
