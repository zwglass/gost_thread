"""Install GOST runtime configuration and systemd services.

This is the Python equivalent of ``scripts/install_gost.sh``. It resolves the
GOST executable through an explicit API argument, ``PATH``, or the default
system location, preserves existing installed configs, and optionally installs
and enables the GOST systemd units.
"""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from gost_thread.base_apis.baseapi_service_control import CommandRunner
from gost_thread.base_apis.baseapi_status import (
    GOST_CLIENT_SERVICE,
    GOST_SERVER_SERVICE,
)

DEFAULT_CONFIG_DIR: Final = Path("/etc/gost-thread")
DEFAULT_SYSTEMD_DIR: Final = Path("/etc/systemd/system")
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
DEFAULT_CONFIG_DIRECTORY_MODE: Final = 0o755
DEFAULT_CONFIG_FILE_MODE: Final = 0o644
DEFAULT_GOST_BIN: Final = Path("/usr/local/bin/gost")

CONFIG_FILE_NAMES: Final = ("server.env", "client.env")
GOST_SERVICE_NAMES: Final = (GOST_SERVER_SERVICE, GOST_CLIENT_SERVICE)
_SERVICE_FILE_NAMES: Final = {
    GOST_SERVER_SERVICE: "gost-server.service",
    GOST_CLIENT_SERVICE: "gost-client.service",
}
_TOML_SERVICE_FILE_NAMES: Final = {
    GOST_SERVER_SERVICE: "gost-server.toml.service",
    GOST_CLIENT_SERVICE: "gost-client.toml.service",
}

SystemctlAvailability = Callable[[], bool]


class GostInstallError(RuntimeError):
    """Base error for GOST configuration and service installation."""


class GostConfigError(GostInstallError):
    """Raised when an effective GOST configuration file is invalid."""


class GostBinConfigError(GostConfigError):
    """Raised when the API cannot resolve a valid GOST executable."""


class GostBinNotExecutableError(GostBinConfigError, FileNotFoundError):
    """Raised when the configured GOST binary cannot be executed."""


class GostPermissionError(GostInstallError, PermissionError):
    """Raised when installation targets system paths without root access."""


class GostSystemdError(GostInstallError):
    """Raised when installing systemd units fails."""


class GostRole(StrEnum):
    """Services enabled by one GOST installation."""

    SERVER = "server"
    CLIENT = "client"
    BOTH = "both"

    @classmethod
    def parse(cls, value: str | GostRole) -> GostRole:
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            choices = ", ".join(item.value for item in cls)
            raise GostInstallError(
                f"Invalid role {value!r}; expected one of: {choices}"
            ) from exc


class GostInstallStatus(StrEnum):
    """Outcome of one GOST installation request."""

    CONFIG_ONLY = "config-only"
    INSTALLED = "installed"


@dataclass(frozen=True, slots=True)
class GostInstallResult:
    """JSON-serializable result of installing GOST configuration."""

    status: GostInstallStatus
    role: GostRole
    gost_bin: Path
    config_dir: Path
    installed_config_files: tuple[Path, ...] = ()
    preserved_config_files: tuple[Path, ...] = ()
    installed_services: tuple[str, ...] = ()
    enabled_services: tuple[str, ...] = ()
    disabled_services: tuple[str, ...] = ()
    systemd_manager_reloaded: bool = False
    warning: str | None = None

    @property
    def succeeded(self) -> bool:
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status.value,
            "role": self.role.value,
            "gost_bin": str(self.gost_bin),
            "config_dir": str(self.config_dir),
            "installed_config_files": [
                str(path) for path in self.installed_config_files
            ],
            "preserved_config_files": [
                str(path) for path in self.preserved_config_files
            ],
            "installed_services": list(self.installed_services),
            "enabled_services": list(self.enabled_services),
            "disabled_services": list(self.disabled_services),
            "systemd_manager_reloaded": self.systemd_manager_reloaded,
            "warning": self.warning,
            "succeeded": self.succeeded,
        }


def _default_project_dir(environment: Mapping[str, str]) -> Path:
    configured = environment.get("GOST_THREAD_PROJECT_DIR")
    candidates = [
        Path(configured) if configured else None,
        Path(__file__).resolve().parents[3],
        Path.cwd(),
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        if (
            (candidate / "configs/server.env").is_file()
            and (candidate / "systemd/gost-server.service").is_file()
        ):
            return candidate
    return Path(__file__).resolve().parents[3]


def _systemctl_arguments(
    command: str | Sequence[str] | None,
    environment: Mapping[str, str],
) -> tuple[str, ...]:
    if command is None:
        parts = shlex.split(
            environment.get("GOST_THREAD_SYSTEMCTL", "systemctl")
        )
    elif isinstance(command, str):
        parts = shlex.split(command)
    else:
        parts = list(command)

    if not parts or not all(part for part in parts):
        raise GostInstallError("systemctl command must not be empty")
    return tuple(parts)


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


def _default_systemctl_available(command: Sequence[str]) -> bool:
    return shutil.which(command[0]) is not None


def _install_bytes(
    source: Path,
    destination: Path,
    *,
    mode: int,
) -> None:
    try:
        content = source.read_bytes()
    except FileNotFoundError as exc:
        raise GostInstallError(f"Missing installation source: {source}") from exc
    except OSError as exc:
        raise GostInstallError(
            f"Unable to read installation source {source}: {exc}"
        ) from exc

    destination.parent.mkdir(
        parents=True,
        mode=DEFAULT_CONFIG_DIRECTORY_MODE,
        exist_ok=True,
    )
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=destination.parent,
            prefix=f".{destination.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.fchmod(temporary.fileno(), mode)
        os.replace(temporary_path, destination)
        _fsync_directory(destination.parent)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise GostInstallError(
            f"Unable to install {destination}: {exc}"
        ) from exc


def _install_text(content: str, destination: Path, *, mode: int) -> None:
    descriptor, temporary_source = tempfile.mkstemp(
        prefix="gost-thread-unit-",
        suffix=".tmp",
    )
    source = Path(temporary_source)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        _install_bytes(source, destination, mode=mode)
    finally:
        source.unlink(missing_ok=True)


def _fsync_directory(path: Path) -> None:
    if not hasattr(os, "O_DIRECTORY"):
        return
    try:
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY)
    except OSError:
        return
    try:
        os.fsync(descriptor)
    except OSError:
        pass
    finally:
        os.close(descriptor)


class BaseApiInstallGost:
    """Install GOST configs and systemd units using explicit paths."""

    def __init__(
        self,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        template_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
        systemd_template_dir: str | os.PathLike[str] | None = None,
        role: str | GostRole = GostRole.BOTH,
        use_systemd: bool = True,
        systemctl_command: str | Sequence[str] | None = None,
        command_runner: CommandRunner | None = None,
        systemctl_available: SystemctlAvailability | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        environ: Mapping[str, str] | None = None,
        require_root: bool = True,
        gost_bin: str | os.PathLike[str] | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")

        environment = dict(os.environ if environ is None else environ)
        selected_project_dir = Path(
            project_dir
            if project_dir is not None
            else _default_project_dir(environment)
        )
        self.config_dir = Path(
            config_dir
            if config_dir is not None
            else environment.get(
                "GOST_THREAD_CONFIG_DIR",
                str(DEFAULT_CONFIG_DIR),
            )
        )
        self.template_dir = Path(
            template_dir
            if template_dir is not None
            else selected_project_dir / "configs"
        )
        self.toml_config_file = self.config_dir / "config.toml"
        self.toml_template_file = (
            self.template_dir / "config.toml"
            if (self.template_dir / "config.toml").is_file()
            else self.template_dir / "config.example.toml"
        )
        self.toml_miners_file = self.config_dir / "miners.toml"
        self.toml_miners_template_file = (
            self.template_dir / "miners.toml"
            if (self.template_dir / "miners.toml").is_file()
            else self.template_dir / "miners.example.toml"
        )
        self.systemd_dir = Path(
            systemd_dir
            if systemd_dir is not None
            else environment.get(
                "GOST_THREAD_SYSTEMD_DIR",
                str(DEFAULT_SYSTEMD_DIR),
            )
        )
        self.systemd_template_dir = Path(
            systemd_template_dir
            if systemd_template_dir is not None
            else selected_project_dir / "systemd"
        )
        self.role = GostRole.parse(role)
        self.use_systemd = use_systemd
        self.systemctl_command = _systemctl_arguments(
            systemctl_command,
            environment,
        )
        self.timeout = timeout
        self.require_root = require_root
        self.gost_bin = Path(gost_bin) if gost_bin is not None else None
        self.environment = environment
        self._command_runner = command_runner or _default_command_runner
        self._systemctl_available = systemctl_available or (
            lambda: _default_systemctl_available(self.systemctl_command)
        )

    def effective_config_file(self, name: str) -> Path:
        """Return the installed config or its project template fallback."""

        if name not in CONFIG_FILE_NAMES:
            raise GostConfigError(f"Unknown GOST config file: {name!r}")

        installed = self.config_dir / name
        if installed.is_file():
            return installed

        template = self.template_dir / name
        if template.is_file():
            return template

        raise GostConfigError(
            f"Config file not found in installed configs or templates: "
            f"{installed}, {template}"
        )

    def get_gost_bin_path(
        self,
        *,
        require_executable: bool = True,
    ) -> Path:
        """Return the common executable ``GOST_BIN`` path.

        The path is owned by this API. Set ``require_executable=False`` to
        inspect the resolved path before installing the binary.
        """

        path, _source = self._resolve_gost_bin()
        if not path.is_absolute():
            raise GostBinConfigError(
                f"resolved gost executable must be absolute: {path}"
            )
        if require_executable and (
            not path.is_file() or not os.access(path, os.X_OK)
        ):
            raise GostBinNotExecutableError(
                "gost is not installed or is not executable at "
                f"{path}. Install gost first or pass an explicit API "
                "gost_bin path."
            )
        return path

    def get_gost_bin_path_info(self) -> dict[str, Any]:
        """Return a JSON-serializable snapshot of the effective GOST binary."""

        path = self.get_gost_bin_path(require_executable=False)
        _resolved, source = self._resolve_gost_bin()
        return {
            "path": str(path),
            "exists": path.is_file(),
            "executable": path.is_file() and os.access(path, os.X_OK),
            "source": source,
        }

    def check_gost_installed(self) -> Path:
        """Resolve the API-owned GOST executable and require it to be runnable."""

        return self.get_gost_bin_path(require_executable=True)

    def install_config_files(
        self,
    ) -> tuple[tuple[Path, ...], tuple[Path, ...]]:
        """Install missing configs and preserve every existing config."""

        self.config_dir.mkdir(
            parents=True,
            mode=DEFAULT_CONFIG_DIRECTORY_MODE,
            exist_ok=True,
        )
        if (
            self.toml_config_file.is_file()
            or self.toml_template_file.is_file()
        ):
            installed: list[Path] = []
            preserved: list[Path] = []
            for source, destination, mode in (
                (
                    self.toml_template_file,
                    self.toml_config_file,
                    0o600,
                ),
                (
                    self.toml_miners_template_file,
                    self.toml_miners_file,
                    0o644,
                ),
            ):
                if destination.is_file():
                    preserved.append(destination)
                elif source.is_file():
                    _install_bytes(source, destination, mode=mode)
                    installed.append(destination)
            return tuple(installed), tuple(preserved)

        installed: list[Path] = []
        preserved: list[Path] = []

        for name in CONFIG_FILE_NAMES:
            destination = self.config_dir / name
            if destination.is_file():
                preserved.append(destination)
                continue

            source = self.template_dir / name
            _install_bytes(
                source,
                destination,
                mode=DEFAULT_CONFIG_FILE_MODE,
            )
            installed.append(destination)

        return tuple(installed), tuple(preserved)

    def _resolve_gost_bin(self) -> tuple[Path, str]:
        if self.gost_bin is not None:
            return self.gost_bin, "explicit-api"
        search_path = self.environment.get(
            "PATH",
            os.environ.get("PATH", ""),
        )
        discovered = shutil.which("gost", path=search_path)
        if discovered:
            return Path(discovered), "PATH"
        return DEFAULT_GOST_BIN, "default"

    def install(
        self,
        *,
        role: str | GostRole | None = None,
        no_systemd: bool | None = None,
    ) -> GostInstallResult:
        """Validate GOST and install configs plus the requested systemd units."""

        selected_role = self.role if role is None else GostRole.parse(role)
        skip_systemd = (not self.use_systemd) if no_systemd is None else no_systemd
        self._ensure_permissions(skip_systemd)
        gost_bin = self.check_gost_installed()
        installed_configs, preserved_configs = self.install_config_files()

        if skip_systemd:
            return GostInstallResult(
                status=GostInstallStatus.CONFIG_ONLY,
                role=selected_role,
                gost_bin=gost_bin,
                config_dir=self.config_dir,
                installed_config_files=installed_configs,
                preserved_config_files=preserved_configs,
                warning="Installed configuration without systemd services",
            )

        if not self._systemctl_available():
            return GostInstallResult(
                status=GostInstallStatus.CONFIG_ONLY,
                role=selected_role,
                gost_bin=gost_bin,
                config_dir=self.config_dir,
                installed_config_files=installed_configs,
                preserved_config_files=preserved_configs,
                warning=(
                    "systemctl is not available; installed configuration "
                    "without systemd services"
                ),
            )

        self._install_systemd_units()
        self._run_systemctl_checked("daemon-reload")

        enabled = self._services_for_role(selected_role)
        disabled: list[str] = []
        opposite = tuple(
            service for service in GOST_SERVICE_NAMES if service not in enabled
        )
        for service in enabled:
            self._run_systemctl_checked("enable", service)
        for service in opposite:
            # Match install_gost.sh: failure to disable the unused service does
            # not invalidate the requested role installation.
            if self._run_systemctl("disable", service).returncode == 0:
                disabled.append(service)

        return GostInstallResult(
            status=GostInstallStatus.INSTALLED,
            role=selected_role,
            gost_bin=gost_bin,
            config_dir=self.config_dir,
            installed_config_files=installed_configs,
            preserved_config_files=preserved_configs,
            installed_services=GOST_SERVICE_NAMES,
            enabled_services=enabled,
            disabled_services=tuple(disabled),
            systemd_manager_reloaded=True,
        )

    def _install_systemd_units(self) -> None:
        self.systemd_dir.mkdir(
            parents=True,
            mode=DEFAULT_CONFIG_DIRECTORY_MODE,
            exist_ok=True,
        )
        for service in GOST_SERVICE_NAMES:
            if self._uses_toml_config():
                name = _TOML_SERVICE_FILE_NAMES[service]
                source = self.systemd_template_dir / name
                try:
                    content = source.read_text(encoding="utf-8")
                except OSError as exc:
                    raise GostSystemdError(
                        f"Unable to read systemd template {source}: {exc}"
                    ) from exc
                content = content.replace(
                    "@PYTHON@",
                    sys.executable,
                ).replace(
                    "@CONFIG_DIR@",
                    str(self.config_dir),
                )
                _install_text(
                    content,
                    self.systemd_dir / service,
                    mode=DEFAULT_CONFIG_FILE_MODE,
                )
            else:
                name = _SERVICE_FILE_NAMES[service]
                _install_bytes(
                    self.systemd_template_dir / name,
                    self.systemd_dir / name,
                    mode=DEFAULT_CONFIG_FILE_MODE,
                )

    def _uses_toml_config(self) -> bool:
        return (
            self.toml_config_file.is_file()
            or self.toml_template_file.is_file()
        )

    def _run_systemctl(
        self,
        *arguments: str,
    ) -> subprocess.CompletedProcess[str]:
        argv = (*self.systemctl_command, *arguments)
        try:
            return self._command_runner(
                argv,
                timeout=self.timeout,
                env=None,
            )
        except FileNotFoundError as exc:
            raise GostSystemdError(
                f"systemctl command not found: {self.systemctl_command[0]}"
            ) from exc
        except PermissionError as exc:
            raise GostSystemdError(
                f"permission denied while running "
                f"{self.systemctl_command[0]}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise GostSystemdError(
                f"systemctl timed out after {self.timeout:g} seconds"
            ) from exc
        except OSError as exc:
            raise GostSystemdError(
                f"unable to run systemctl: {exc}"
            ) from exc

    def _run_systemctl_checked(self, *arguments: str) -> None:
        result = self._run_systemctl(*arguments)
        if result.returncode == 0:
            return
        detail = (result.stderr or result.stdout).strip()
        if not detail:
            detail = f"command exited with status {result.returncode}"
        raise GostSystemdError(
            f"systemctl {' '.join(arguments)} failed: {detail}"
        )

    def _ensure_permissions(
        self,
        no_systemd: bool,
    ) -> None:
        if not self.require_root or os.name != "posix":
            return
        if not hasattr(os, "geteuid") or os.geteuid() == 0:
            return

        targets = [self.config_dir]
        if not no_systemd:
            targets.append(self.systemd_dir)
        protected = (DEFAULT_CONFIG_DIR, DEFAULT_SYSTEMD_DIR)
        if any(
            _same_path(target, default)
            for target in targets
            for default in protected
        ):
            raise GostPermissionError(
                "Installing GOST to system paths requires root privileges"
            )

    @staticmethod
    def _services_for_role(role: GostRole) -> tuple[str, ...]:
        if role is GostRole.SERVER:
            return (GOST_SERVER_SERVICE,)
        if role is GostRole.CLIENT:
            return (GOST_CLIENT_SERVICE,)
        return GOST_SERVICE_NAMES


def _same_path(first: Path, second: Path) -> bool:
    try:
        return first.resolve(strict=False) == second.resolve(strict=False)
    except OSError:
        return first == second


def install_gost(
    *,
    role: str | GostRole = GostRole.BOTH,
    no_systemd: bool = False,
    config_dir: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] | None = None,
    template_dir: str | os.PathLike[str] | None = None,
    systemd_dir: str | os.PathLike[str] | None = None,
    systemd_template_dir: str | os.PathLike[str] | None = None,
    systemctl_command: str | Sequence[str] | None = None,
    command_runner: CommandRunner | None = None,
    systemctl_available: SystemctlAvailability | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    environ: Mapping[str, str] | None = None,
    require_root: bool = True,
    gost_bin: str | os.PathLike[str] | None = None,
) -> GostInstallResult:
    """Install GOST configs and services through the native Python API."""

    installer = BaseApiInstallGost(
        config_dir=config_dir,
        project_dir=project_dir,
        template_dir=template_dir,
        systemd_dir=systemd_dir,
        systemd_template_dir=systemd_template_dir,
        role=role,
        systemctl_command=systemctl_command,
        command_runner=command_runner,
        systemctl_available=systemctl_available,
        timeout=timeout,
        environ=environ,
        require_root=require_root,
        gost_bin=gost_bin,
    )
    return installer.install(no_systemd=no_systemd)


def get_gost_bin_path(
    *,
    config_dir: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] | None = None,
    template_dir: str | os.PathLike[str] | None = None,
    require_executable: bool = True,
    environ: Mapping[str, str] | None = None,
    gost_bin: str | os.PathLike[str] | None = None,
) -> Path:
    """Return the common ``GOST_BIN`` path from effective configs."""

    installer = BaseApiInstallGost(
        config_dir=config_dir,
        project_dir=project_dir,
        template_dir=template_dir,
        environ=environ,
        gost_bin=gost_bin,
    )
    return installer.get_gost_bin_path(
        require_executable=require_executable,
    )


def get_gost_bin_path_info(
    *,
    config_dir: str | os.PathLike[str] | None = None,
    project_dir: str | os.PathLike[str] | None = None,
    template_dir: str | os.PathLike[str] | None = None,
    environ: Mapping[str, str] | None = None,
    gost_bin: str | os.PathLike[str] | None = None,
) -> dict[str, Any]:
    """Return the effective ``GOST_BIN`` path and its config sources."""

    installer = BaseApiInstallGost(
        config_dir=config_dir,
        project_dir=project_dir,
        template_dir=template_dir,
        environ=environ,
        gost_bin=gost_bin,
    )
    return installer.get_gost_bin_path_info()


BaseApiInstallGOST = BaseApiInstallGost
