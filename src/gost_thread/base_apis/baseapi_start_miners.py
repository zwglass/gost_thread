"""Start the Pearl miner service after preparing the GOST client.

This Python API follows ``scripts/start_pearl_miners.sh``: optional profile
options switch the runtime profile, a changed profile restarts the client, and
the miner starts only after the client is active and its local pool endpoint is
reachable.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileSwitchError,
    ProfileSwitchResult,
)
from gost_thread.base_apis.baseapi_service_control import (
    DEFAULT_CLIENT_READY_ATTEMPTS,
    DEFAULT_CLIENT_READY_DELAY_SECONDS,
    DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    BaseApiMinerServiceControl,
    CommandResult,
    CommandRunner,
    InvalidMinerServiceArgumentError,
    ServiceStatusProvider,
    SleepFunction,
    TcpProbe,
    validate_identifier,
)
from gost_thread.base_apis.baseapi_status import ServiceStatus

ProfileSwitcher = Callable[..., ProfileSwitchResult]
NodeEnroller = Callable[..., Any]
NodeAPIRuntime = Any


class MinerStartStatus(StrEnum):
    """Outcome of one Pearl miner start request."""

    STARTED = "started"
    ALREADY_RUNNING = "already-running"
    NOT_INSTALLED = "not-installed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class MinerStartResult:
    """JSON-serializable result of one miner start request."""

    status: MinerStartStatus
    service: str
    service_status: ServiceStatus | None = None
    switched_profile: bool = False
    client_restarted: bool = False
    node_enrolled: bool = False
    api_started: bool = False
    miner_enabled: bool | None = None
    message: str = ""
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status in {
            MinerStartStatus.STARTED,
            MinerStartStatus.ALREADY_RUNNING,
        }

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
            "node_enrolled": self.node_enrolled,
            "api_started": self.api_started,
            "miner_enabled": self.miner_enabled,
            "message": self.message,
            "error": self.error,
            "succeeded": self.succeeded,
        }


class BaseApiStartMiners(BaseApiMinerServiceControl):
    """Prepare the tunnel and start the configured Pearl miner service."""

    def __init__(
        self,
        *,
        profile_switcher: ProfileSwitcher | None = None,
        node_enroller: NodeEnroller | None = None,
        api_runtime: NodeAPIRuntime | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        configuration_syncer: Callable[[], None] | None = None,
        timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
        **kwargs: Any,
    ) -> None:
        super().__init__(timeout=timeout, **kwargs)
        self.profile_switcher = profile_switcher
        self.node_enroller = node_enroller
        self.api_runtime = api_runtime
        self.profile_config_dir = config_dir
        self.configuration_syncer = configuration_syncer

    def start_miner(
        self,
        *,
        pool: str | None = None,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
    ) -> MinerStartResult:
        """Start the miner, optionally switching to ``pool`` and ``miner`` first."""

        options = tuple(miner_args)
        node_enrolled = False
        api_started = False
        try:
            self._validate_profile_options(pool, miner, options)
        except InvalidMinerServiceArgumentError as exc:
            return self._failure(str(exc))

        self._sync_configuration()

        if self.node_enroller is not None:
            try:
                enrollment = self.node_enroller()
            except Exception as exc:
                return self._failure(
                    f"Unable to enroll node: {exc}",
                )
            node_enrolled = bool(
                getattr(enrollment, "enrolled", False)
            )

        if self.api_runtime is not None:
            api_error = self.api_runtime.start_api()
            if api_error:
                return self._failure(
                    f"Unable to start node API: {api_error}",
                    node_enrolled=node_enrolled,
                )
            api_started = True

        switched_profile = pool is not None
        client_restarted = False
        if switched_profile:
            switched, error = self._switch_profile(pool, miner, options)
            if not switched:
                return self._failure(
                    error or "Unable to switch the miner profile",
                    switched_profile=True,
                    node_enrolled=node_enrolled,
                    api_started=api_started,
                )

            self._sync_configuration()
            _, start_result = self.restart_client()
            client_restarted = True
            if not start_result.succeeded:
                return self._failure(
                    self._command_error(
                        start_result,
                        f"Unable to restart {self.client_service_name}",
                    ),
                    switched_profile=True,
                    client_restarted=True,
                    node_enrolled=node_enrolled,
                    api_started=api_started,
                )

        client_ready, readiness_error = self.client_is_ready()
        if not client_ready:
            if not client_restarted:
                _, start_result = self.restart_client()
                client_restarted = True
                if not start_result.succeeded:
                    return self._failure(
                        self._command_error(
                            start_result,
                            f"Unable to restart {self.client_service_name}",
                        ),
                        switched_profile=switched_profile,
                        client_restarted=True,
                        node_enrolled=node_enrolled,
                        api_started=api_started,
                    )

                client_ready, readiness_error = self.client_is_ready()

            if not client_ready:
                return self._failure(
                    readiness_error
                    or f"{self.client_service_name} is not ready",
                    switched_profile=switched_profile,
                    client_restarted=client_restarted,
                    node_enrolled=node_enrolled,
                    api_started=api_started,
                )

        if not self.service_exists(self.service_name):
            return MinerStartResult(
                status=MinerStartStatus.NOT_INSTALLED,
                service=self.service_name,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                node_enrolled=node_enrolled,
                api_started=api_started,
                message=f"{self.service_name} is not installed",
                error=f"{self.service_name} is not installed",
            )

        service_status = self.get_service_status(self.service_name)
        if service_status.unit_file_state != "enabled":
            enable_result = self.run_systemctl("enable", self.service_name)
            if not enable_result.succeeded:
                return self._failure(
                    self._command_error(
                        enable_result,
                        f"Unable to enable {self.service_name}",
                    ),
                    switched_profile=switched_profile,
                    client_restarted=client_restarted,
                    node_enrolled=node_enrolled,
                    api_started=api_started,
                )

        start_result = self.run_systemctl("start", self.service_name)
        service_status = self.get_service_status(self.service_name)
        miner_enabled = service_status.unit_file_state == "enabled"

        if not start_result.succeeded:
            return MinerStartResult(
                status=MinerStartStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                node_enrolled=node_enrolled,
                api_started=api_started,
                miner_enabled=miner_enabled,
                message=f"Unable to start {self.service_name}",
                error=self._command_error(
                    start_result,
                    f"Unable to start {self.service_name}",
                ),
            )

        if not service_status.is_running:
            error = service_status.query_error or (
                f"{self.service_name} is "
                f"{service_status.active_state}/{service_status.sub_state}"
            )
            return MinerStartResult(
                status=MinerStartStatus.FAILED,
                service=self.service_name,
                service_status=service_status,
                switched_profile=switched_profile,
                client_restarted=client_restarted,
                node_enrolled=node_enrolled,
                api_started=api_started,
                miner_enabled=miner_enabled,
                message=f"{self.service_name} did not start",
                error=error,
            )

        return MinerStartResult(
            status=MinerStartStatus.STARTED,
            service=self.service_name,
            service_status=service_status,
            switched_profile=switched_profile,
            client_restarted=client_restarted,
            node_enrolled=node_enrolled,
            api_started=api_started,
            miner_enabled=miner_enabled,
            message=f"Started {self.service_name}",
        )

    def start_miners(
        self,
        *,
        pool: str | None = None,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
    ) -> tuple[MinerStartResult, ...]:
        """Return a one-item tuple for symmetry with ``install_miners``."""

        return (
            self.start_miner(
                pool=pool,
                miner=miner,
                miner_args=miner_args,
            ),
        )

    def _sync_configuration(self) -> None:
        if self.configuration_syncer is not None:
            self.configuration_syncer()

    def _switch_profile(
        self,
        pool: str,
        miner: str | None,
        miner_args: Sequence[str],
    ) -> tuple[bool, str | None]:
        try:
            if self.profile_switcher is not None:
                result = self.profile_switcher(
                    pool=pool,
                    miner=miner,
                    miner_args=tuple(miner_args),
                )
            else:
                result = BaseApiSwitchProfile(
                    config_dir=(
                        self.profile_config_dir
                        if self.profile_config_dir is not None
                        else self.runtime_file.parent
                    ),
                    runtime_file=self.runtime_file,
                    restart_services=False,
                    systemctl_command=self.systemctl_command,
                ).switch(
                    pool,
                    miner=miner,
                    miner_args=miner_args,
                )
        except ProfileSwitchError as exc:
            return False, str(exc)

        if result.succeeded:
            return True, None
        return False, "Unable to switch the miner profile"

    @staticmethod
    def _validate_profile_options(
        pool: str | None,
        miner: str | None,
        miner_args: Sequence[str],
    ) -> None:
        if pool is None:
            if miner is not None or miner_args:
                raise InvalidMinerServiceArgumentError(
                    "pool is required when miner or miner_args are provided"
                )
            return
        validate_identifier("pool", pool)
        if miner is not None:
            validate_identifier("miner", miner)

    @staticmethod
    def _command_error(result: CommandResult, fallback: str) -> str:
        detail = result.error_message
        return f"{fallback}: {detail}" if detail else fallback

    def _failure(
        self,
        error: str,
        *,
        switched_profile: bool = False,
        client_restarted: bool = False,
        node_enrolled: bool = False,
        api_started: bool = False,
    ) -> MinerStartResult:
        return MinerStartResult(
            status=MinerStartStatus.FAILED,
            service=self.service_name,
            switched_profile=switched_profile,
            client_restarted=client_restarted,
            node_enrolled=node_enrolled,
            api_started=api_started,
            message=f"Unable to start {self.service_name}",
            error=error,
        )


def start_miner(
    *,
    pool: str | None = None,
    miner: str | None = None,
    miner_args: Sequence[str] = (),
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    runtime_file: str | os.PathLike[str] | None = None,
    profile_switcher: ProfileSwitcher | None = None,
    node_enroller: NodeEnroller | None = None,
    api_runtime: NodeAPIRuntime | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    client_ready_attempts: int = DEFAULT_CLIENT_READY_ATTEMPTS,
    client_ready_delay: float = DEFAULT_CLIENT_READY_DELAY_SECONDS,
    tcp_probe_timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
    tcp_probe: TcpProbe | None = None,
    sleep: SleepFunction | None = None,
) -> MinerStartResult:
    """Start the miner service using the legacy service-control semantics."""

    return BaseApiStartMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        runtime_file=runtime_file,
        profile_switcher=profile_switcher,
        node_enroller=node_enroller,
        api_runtime=api_runtime,
        config_dir=config_dir,
        timeout=timeout,
        client_ready_attempts=client_ready_attempts,
        client_ready_delay=client_ready_delay,
        tcp_probe_timeout=tcp_probe_timeout,
        command_runner=command_runner,
        status_provider=status_provider,
        tcp_probe=tcp_probe,
        sleep=sleep,
    ).start_miner(
        pool=pool,
        miner=miner,
        miner_args=miner_args,
    )


def start_miners(
    *,
    pool: str | None = None,
    miner: str | None = None,
    miner_args: Sequence[str] = (),
    systemctl_command: str | Sequence[str] | None = None,
    use_sudo: bool | None = None,
    runtime_file: str | os.PathLike[str] | None = None,
    profile_switcher: ProfileSwitcher | None = None,
    node_enroller: NodeEnroller | None = None,
    api_runtime: NodeAPIRuntime | None = None,
    config_dir: str | os.PathLike[str] | None = None,
    timeout: float = DEFAULT_SERVICE_ACTION_TIMEOUT_SECONDS,
    client_ready_attempts: int = DEFAULT_CLIENT_READY_ATTEMPTS,
    client_ready_delay: float = DEFAULT_CLIENT_READY_DELAY_SECONDS,
    tcp_probe_timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    status_provider: ServiceStatusProvider | None = None,
    tcp_probe: TcpProbe | None = None,
    sleep: SleepFunction | None = None,
) -> tuple[MinerStartResult, ...]:
    """Start the Pearl miner service and return a result tuple."""

    return BaseApiStartMiners(
        systemctl_command=systemctl_command,
        use_sudo=use_sudo,
        runtime_file=runtime_file,
        profile_switcher=profile_switcher,
        node_enroller=node_enroller,
        api_runtime=api_runtime,
        config_dir=config_dir,
        timeout=timeout,
        client_ready_attempts=client_ready_attempts,
        client_ready_delay=client_ready_delay,
        tcp_probe_timeout=tcp_probe_timeout,
        command_runner=command_runner,
        status_provider=status_provider,
        tcp_probe=tcp_probe,
        sleep=sleep,
    ).start_miners(
        pool=pool,
        miner=miner,
        miner_args=miner_args,
    )


BaseApiStartPearlMiners = BaseApiStartMiners
