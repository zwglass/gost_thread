"""Configuration for the GOST Thread HTTP API process."""

from __future__ import annotations

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from gost_thread.base_utils.paths import AppScope, PathLayout

DEFAULT_CONFIG_DIR: Final = Path("/etc/gost-thread")
DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8765
DEFAULT_API_TIMEOUT_SECONDS: Final = 60.0


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict=False)


def _default_project_dir(environment: Mapping[str, str]) -> Path:
    configured = environment.get("GOST_THREAD_PROJECT_DIR")
    if configured:
        return _absolute_path(configured)

    candidates = [
        Path.cwd(),
        Path(__file__).resolve().parents[3],
        *Path.cwd().resolve().parents,
    ]
    for candidate in candidates:
        if (
            (candidate / "configs").is_dir()
            and (candidate / "systemd").is_dir()
        ):
            return candidate
    return Path(__file__).resolve().parents[3]


def _default_config_dir(
    project_dir: Path,
    environment: Mapping[str, str],
) -> Path:
    configured = environment.get("GOST_THREAD_CONFIG_DIR")
    if configured:
        return _absolute_path(configured)
    if (project_dir / ".git").exists() and (project_dir / "configs").is_dir():
        return project_dir / "configs"
    return DEFAULT_CONFIG_DIR


@dataclass(frozen=True, slots=True)
class APISettings:
    """Runtime settings shared by all HTTP API requests."""

    config_dir: Path
    project_dir: Path
    systemd_dir: Path | None = None
    miners_dir: Path | None = None
    scope: AppScope | None = None
    systemctl_command: str | None = None
    use_sudo: bool | None = None
    api_token: str | None = None
    timeout: float = DEFAULT_API_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if self.api_token is not None and not self.api_token:
            object.__setattr__(self, "api_token", None)

    @classmethod
    def from_environment(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
        miners_dir: str | os.PathLike[str] | None = None,
        scope: AppScope | str | None = None,
        systemctl_command: str | None = None,
        use_sudo: bool | None = None,
        timeout: float = DEFAULT_API_TIMEOUT_SECONDS,
    ) -> APISettings:
        values = dict(os.environ if environ is None else environ)
        selected_project = (
            _absolute_path(project_dir)
            if project_dir is not None
            else _default_project_dir(values)
        )
        selected_config = (
            _absolute_path(config_dir)
            if config_dir is not None
            else _default_config_dir(selected_project, values)
        )

        selected_systemd = systemd_dir
        if selected_systemd is None:
            selected_systemd = values.get("GOST_THREAD_SYSTEMD_DIR")
        selected_miners = miners_dir
        if selected_miners is None:
            selected_miners = values.get("GOST_THREAD_MINERS_DIR")
            if selected_miners is None:
                selected_miners = values.get("PEARL_MINERS_DIR")
        selected_scope = scope
        if selected_scope is None:
            selected_scope = values.get("GOST_THREAD_SCOPE")
        selected_systemctl = systemctl_command
        if selected_systemctl is None:
            selected_systemctl = values.get("GOST_THREAD_SYSTEMCTL")
        selected_use_sudo = use_sudo
        if selected_use_sudo is None and "GOST_THREAD_USE_SUDO" in values:
            selected_use_sudo = values["GOST_THREAD_USE_SUDO"] == "1"
        token = values.get("GOST_THREAD_API_TOKEN", "").strip() or None

        return cls(
            config_dir=selected_config,
            project_dir=selected_project,
            systemd_dir=(
                _absolute_path(selected_systemd)
                if selected_systemd is not None
                else None
            ),
            miners_dir=(
                _absolute_path(selected_miners)
                if selected_miners is not None
                else None
            ),
            scope=AppScope.parse(selected_scope) if selected_scope else None,
            systemctl_command=selected_systemctl,
            use_sudo=selected_use_sudo,
            api_token=token,
            timeout=timeout,
        )

    def miner_layout(self, environ: Mapping[str, str] | None = None) -> PathLayout:
        """Return the miner layout using explicit API settings first."""

        base = PathLayout.from_environment(
            scope=self.scope,
            environ=environ,
        )
        if self.config_dir == base.config_dir and self.miners_dir is None:
            return base
        return PathLayout(
            scope=base.scope,
            config_dir=self.config_dir,
            data_dir=base.data_dir,
            cache_dir=base.cache_dir,
            state_dir=base.state_dir,
            log_dir=base.log_dir,
            runtime_dir=base.runtime_dir,
            miners_dir=self.miners_dir or base.miners_dir,
        )
