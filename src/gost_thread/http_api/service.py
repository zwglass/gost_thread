"""Application orchestration used by the HTTP transport."""

from __future__ import annotations

import os
from collections.abc import Sequence
from typing import Any

from gost_thread.base_apis.baseapi_diagnostics import (
    DiagnosticCommandResult,
    get_miner_journal_result,
    get_nvidia_smi_result,
)
from gost_thread.base_apis.baseapi_install_gost import install_gost
from gost_thread.base_apis.baseapi_install_miners import (
    MINER_IDS,
    BaseApiInstallMiners,
    MinerInstallResult,
)
from gost_thread.base_apis.baseapi_manage_services import (
    ServiceActionResult,
    manage_service,
)
from gost_thread.base_apis.baseapi_restart_miners import restart_miner
from gost_thread.base_apis.baseapi_start_miners import start_miner
from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    GOST_CLIENT_SERVICE,
    GOST_SERVER_SERVICE,
    MiningStatus,
    get_mining_status,
)
from gost_thread.base_apis.baseapi_stop_miners import stop_miner
from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileSwitchResult,
    ProfileSummary,
    ProfileValidationResult,
)
from gost_thread.http_api.settings import APISettings

GOST_SERVICES = (GOST_SERVER_SERVICE, GOST_CLIENT_SERVICE)


def _profile_result_data(result: ProfileSwitchResult) -> dict[str, Any]:
    """Return profile metadata without exposing generated miner arguments."""

    return {
        "pool": result.pool,
        "miner": result.miner,
        "target_host": result.target_host,
        "target_port": result.target_port,
        "local_forward": result.local_forward,
        "miner_bin": result.miner_bin,
        "miner_workdir": result.miner_workdir,
        "miner_args_count": len(result.miner_args),
        "client_config_file": str(result.client_config_file),
        "miner_config_file": str(result.miner_config_file),
        "restored_profile_values": list(result.restored_profile_values),
        "krig_redirect_action": result.krig_redirect_action,
        "services_restarted": list(result.services_restarted),
        "restored_config_files": [
            str(path) for path in result.restored_config_files
        ],
        "succeeded": result.succeeded,
    }


class HTTPAPIService:
    """Shared application service behind every HTTP endpoint."""

    def __init__(
        self,
        settings: APISettings,
        *,
        environ: dict[str, str] | None = None,
    ) -> None:
        self.settings = settings
        self.environment = dict(os.environ if environ is None else environ)

    def status(
        self,
        service_names: Sequence[str] | None = None,
    ) -> MiningStatus:
        return get_mining_status(
            service_names=(
                DEFAULT_SERVICE_NAMES
                if service_names is None
                else tuple(service_names)
            ),
            systemctl_command=self.settings.systemctl_command,
            timeout=min(self.settings.timeout, 10.0),
        )

    def services_status(self) -> MiningStatus:
        return self.status(GOST_SERVICES)

    def _profile_api(
        self,
        *,
        restart_services: bool | None = None,
    ) -> BaseApiSwitchProfile:
        return BaseApiSwitchProfile(
            config_dir=self.settings.config_dir,
            project_dir=self.settings.project_dir,
            restart_services=restart_services,
            systemctl_command=self.settings.systemctl_command,
            environ=self.environment,
        )

    def list_profiles(self) -> tuple[ProfileSummary, ...]:
        return self._profile_api().list_profiles()

    def get_profile(self, pool: str) -> ProfileSummary:
        return self._profile_api().get_profile(pool)

    def validate_profiles(self) -> ProfileValidationResult:
        return self._profile_api().validate_profiles()

    def activate_profile(
        self,
        pool: str,
        *,
        miner: str | None,
        miner_args: Sequence[str],
        restart_services: bool | None,
    ) -> dict[str, Any]:
        result = self._profile_api(
            restart_services=restart_services,
        ).switch(
            pool,
            miner=miner,
            miner_args=miner_args,
        )
        return _profile_result_data(result)

    def _miner_installer(self) -> BaseApiInstallMiners:
        return BaseApiInstallMiners(
            layout=self.settings.miner_layout(self.environment),
            timeout=self.settings.timeout,
        )

    def miner_status(
        self,
        miner_ids: Sequence[str] | None,
    ) -> dict[str, Any]:
        installer = self._miner_installer()
        selected = MINER_IDS if miner_ids is None else tuple(miner_ids)
        return {
            "miners_dir": str(installer.miners_dir),
            "miners": [
                installer.get_miner_path_info(miner_id)
                for miner_id in selected
            ],
        }

    def install_miners(
        self,
        miner_ids: Sequence[str] | None,
        *,
        update: bool,
    ) -> tuple[MinerInstallResult, ...]:
        return self._miner_installer().install_miners(
            miner_ids,
            update=update,
        )

    def start_miner(
        self,
        *,
        pool: str | None,
        miner: str | None,
        miner_args: Sequence[str],
    ) -> dict[str, Any]:
        result = start_miner(
            pool=pool,
            miner=miner,
            miner_args=miner_args,
            systemctl_command=self.settings.systemctl_command,
            use_sudo=self.settings.use_sudo,
            miner_env_file=self.settings.config_dir / "miner.env",
            config_dir=self.settings.config_dir,
            timeout=min(self.settings.timeout, 30.0),
        )
        return result.to_dict()

    def stop_miner(self) -> dict[str, Any]:
        return stop_miner(
            systemctl_command=self.settings.systemctl_command,
            use_sudo=self.settings.use_sudo,
            timeout=min(self.settings.timeout, 30.0),
        ).to_dict()

    def restart_miner(
        self,
        *,
        pool: str | None,
        miner: str | None,
        miner_args: Sequence[str],
    ) -> dict[str, Any]:
        result = restart_miner(
            pool=pool,
            miner=miner,
            miner_args=miner_args,
            systemctl_command=self.settings.systemctl_command,
            use_sudo=self.settings.use_sudo,
            miner_env_file=self.settings.config_dir / "miner.env",
            config_dir=self.settings.config_dir,
            timeout=min(self.settings.timeout, 30.0),
        )
        return result.to_dict()

    def install_services(
        self,
        *,
        role: str,
        no_systemd: bool,
    ) -> dict[str, Any]:
        return install_gost(
            role=role,
            no_systemd=no_systemd,
            config_dir=self.settings.config_dir,
            project_dir=self.settings.project_dir,
            systemd_dir=self.settings.systemd_dir,
            systemctl_command=self.settings.systemctl_command,
            timeout=self.settings.timeout,
        ).to_dict()

    def manage_service(
        self,
        service_name: str,
        action: str,
    ) -> tuple[ServiceActionResult, ...]:
        services = GOST_SERVICES if service_name == "all" else (service_name,)
        return tuple(
            manage_service(
                service,
                action,
                systemctl_command=self.settings.systemctl_command,
                use_sudo=self.settings.use_sudo,
                timeout=min(self.settings.timeout, 30.0),
            )
            for service in services
        )

    def nvidia_smi(
        self,
        arguments: Sequence[str],
    ) -> DiagnosticCommandResult:
        return get_nvidia_smi_result(
            *arguments,
            timeout=min(self.settings.timeout, 30.0),
            environ=self.environment,
        )

    def miner_journal(
        self,
        *,
        unit: str,
        lines: int,
    ) -> DiagnosticCommandResult:
        return get_miner_journal_result(
            unit=unit,
            lines=lines,
            timeout=min(self.settings.timeout, 30.0),
            environ=self.environment,
        )
