"""Restart the Pearl miner after preparing its profile and GOST client.

A restart may optionally apply a pool/miner profile. The client is restarted
when that profile changes or when the current client is not ready. The miner's
enabled state is preserved; only the systemd ``restart`` action is requested.
"""

from __future__ import annotations

import os
from collections.abc import Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from gost_thread.base_apis.baseapi_service_control import (
    DEFAULT_CLIENT_READY_ATTEMPTS,
    DEFAULT_CLIENT_READY_DELAY_SECONDS,
    DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    CommandRunner,
    InvalidMinerServiceArgumentError,
    ServiceStatusProvider,
    SleepFunction,
    TcpProbe,
)
from gost_thread.base_apis.baseapi_start_miners import (
    BaseApiStartMiners,
    ProfileSwitcher,
)
from gost_thread.base_apis.baseapi_status import ServiceStatus


class MinerRestartStatus(StrEnum):
    """Outcome of one Pearl miner restart request."""

    RESTARTED = "restarted"
    NOT_INSTALLED = "not-installed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class MinerRestartResult:
    """JSON-serializable result of one miner restart request."""

    status: MinerRestartStatus
    service: str
    service_status: ServiceStatus | None = None
    switched_profile: bool = False
    client_restarted: bool = False
    miner_enabled: bool | None = None
    message: str = ""
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is MinerRestartStatus.RESTARTED

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "service": self.service,
            "service_status": (
                None
                if self.service_status is None
                else self.service_status.to_dict()
            ),
            "switched_profile": self.switched_profile,
            "client_restarted": self.client_restarted,
            "miner_enabled": self.miner_enabled,
            "message": self.message,
            "error": self.error,
            "succeeded": self.succeeded,
        }


class BaseApiRestartMiners(BaseApiStartMiners):
    """Prepare the tunnel and restart the configured Pearl miner service."""

    def restart_miner(
        self,
        *,
        pool: str | None = None,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
    ) -> MinerRestartResult:
        """Restart the miner, optionally switching to ``pool`` and ``miner``."""

        options = tuple(miner_args)
        try:
            self._validate_profile_options(pool, miner, options)
        except InvalidMinerServiceArgumentError as exc:
            return self._restart_failure(str(exc))

        switched_profile = pool is not None
        client_restarted = False
        if switched_profile:
            switched, error = self._switch_profile(pool, miner, options)
            if not switched:
                return self._restart_failure(
                    error or "Unable to switch the miner profile",
                    switched_profile=True,
                )

            _, start_result = self.restart_client()
            client_restarted = True
            if not start_result.succeeded:
                return self._restart_failure(
                    self._command_error(
                        start_result,
                        f"Unable to restart {self.client_service_name}",
                    ),
                    switched_profile=True,
                    client_restarted=True,
                )

        client_ready, readiness_error = self.client_is_ready()
        if not client_ready:
            if not client_restarted:
                _, start_result = self.restart_client()
                client_restarted = True
                if not start_result.succeeded:
                    return self._restart_failure(
                        self._command_error(
                            start_result,
                            f"Unable to restart {self.client_service_name}",
                        ),
                        switched_profile=switched_profile,
                        client_restarted=True,
                    )

                client_ready, readiness_error = self.client_is_ready()

            if not client_ready:
                return self._restart_failure(
                    readiness_error
                    or f"{self.client_service_name} is not ready",
                    switched_profile=switched_profile,
                    client_restarted=client_restarted,
                )

        if not self.service_exists(self.service_name):
            return MinerRestartResult(
                status=MinerRestartStatus.NOT_INSTALLED,
                service=self.service_name,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                message=f"{self.service_name} is not installed",
                error=f"{self.service_name} is not installed",
            )

        restart_result = self.run_systemctl("restart", self.service_name)
        service_status = self.get_service_status(self.service_name)
        miner_enabled = service_status.unit_file_state == "enabled"

        if not restart_result.succeeded:
            return MinerRestartResult(
                status=MinerRestartStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                miner_enabled=miner_enabled,
                message=f"Unable to restart {self.service_name}",
                error=self._command_error(
                    restart_result,
                    f"Unable to restart {self.service_name}",
                ),
            )

        if not service_status.is_running:
            error = service_status.query_error or (
                f"{self.service_name} is "
                f"{service_status.active_state}/{service_status.sub_state}"
            )
            return MinerRestartResult(
                status=MinerRestartStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                miner_enabled=miner_enabled,
                message=f"{self.service_name} did not restart",
                error=error,
            )

        return MinerRestartResult(
            status=MinerRestartStatus.RESTARTED,
            service=self.service_name,
            service_status=service_status,
            switched_profile=switched_profile,
            client_restarted=client_restarted,
            miner_enabled=miner_enabled,
            message=f"Restarted {self.service_name}",
        )

    def restart_miners(
        self,
        *,
        pool: str | None = None,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
    ) -> tuple[MinerRestartResult, ...]:
        """Return a one-item tuple for symmetry with start/stop APIs."""

        return (
            self.restart_miner(
                pool=pool,
                miner=miner,
                miner_args=miner_args,
            ),
        )

    def _restart_failure(
        self,
        error: str,
        *,
        switched_profile: bool = False,
        client_restarted: bool = False,
    ) -> MinerRestartResult:
        return MinerRestartResult(
            status=MinerRestartStatus.FAILED,
            service=self.service_name,
            switched_profile=switched_profile,
            client_restarted=client_restarted,
            message=f"Unable to restart {self.service_name}",
            error=error,
        )


def restart_miner(
    *,
    pool: str | None = None,
    miner: str | None = None,
    miner_args: Sequence[str] = (),
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    runtime_file: str | os.PathLike[str] | None = None,
    profile_switcher: ProfileSwitcher | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    client_ready_attempts: int = DEFAULT_CLIENT_READY_ATTEMPTS,
    client_ready_delay: float = DEFAULT_CLIENT_READY_DELAY_SECONDS,
    tcp_probe_timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
    tcp_probe: TcpProbe | None = None,
    sleep: SleepFunction | None = None,
) -> MinerRestartResult:
    """Restart the Pearl miner service using the shared service-control rules."""

    return BaseApiRestartMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        runtime_file=runtime_file,
        profile_switcher=profile_switcher,
        config_dir=config_dir,
        timeout=timeout,
        client_ready_attempts=client_ready_attempts,
        client_ready_delay=client_ready_delay,
        tcp_probe_timeout=tcp_probe_timeout,
        command_runner=command_runner,
        status_provider=status_provider,
        tcp_probe=tcp_probe,
        sleep=sleep,
    ).restart_miner(
        pool=pool,
        miner=miner,
        miner_args=miner_args,
    )


def restart_miners(
    *,
    pool: str | None = None,
    miner: str | None = None,
    miner_args: Sequence[str] = (),
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    runtime_file: str | os.PathLike[str] | None = None,
    profile_switcher: ProfileSwitcher | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    client_ready_attempts: int = DEFAULT_CLIENT_READY_ATTEMPTS,
    client_ready_delay: float = DEFAULT_CLIENT_READY_DELAY_SECONDS,
    tcp_probe_timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
    tcp_probe: TcpProbe | None = None,
    sleep: SleepFunction | None = None,
) -> tuple[MinerRestartResult, ...]:
    """Restart the Pearl miner service and return a result tuple."""

    return BaseApiRestartMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        runtime_file=runtime_file,
        profile_switcher=profile_switcher,
        config_dir=config_dir,
        timeout=timeout,
        client_ready_attempts=client_ready_attempts,
        client_ready_delay=client_ready_delay,
        tcp_probe_timeout=tcp_probe_timeout,
        command_runner=command_runner,
        status_provider=status_provider,
        tcp_probe=tcp_probe,
        sleep=sleep,
    ).restart_miners(
        pool=pool,
        miner=miner,
        miner_args=miner_args,
    )


BaseApiRestartPearlMiners = BaseApiRestartMiners
