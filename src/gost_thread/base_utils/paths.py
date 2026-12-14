"""Centralized application path resolution.

All application-owned directories and files must be obtained from
``PathLayout``.  ``platformdirs`` provides the platform defaults; this module
adds explicit user/system scopes, compatibility overrides, and safe joins.
"""

from __future__ import annotations

import os
import re
from collections.abc import Mapping
from enum import StrEnum
from pathlib import Path
from typing import Final

from platformdirs import PlatformDirs

APP_NAME: Final = "gost-thread"
CONFIG_FILE_NAME: Final = "config.toml"
MINERS_CATALOG_FILE_NAME: Final = "miners.toml"
GATEWAY_DB_FILE_NAME: Final = "gateway.sqlite3"
NODE_AUTH_FILE_NAME: Final = "node-auth.toml"
RUNTIME_STATE_FILE_NAME: Final = "runtime.toml"
DEPLOYMENT_CONFIG_DIR: Final = Path("/etc/gost-thread")
SYSTEM_DATA_DIR: Final = Path("/var/lib/gost-thread")
SYSTEM_CACHE_DIR: Final = Path("/var/cache/gost-thread")
SYSTEM_STATE_DIR: Final = SYSTEM_DATA_DIR
SYSTEM_LOG_DIR: Final = Path("/var/log/gost-thread")
SYSTEM_RUNTIME_DIR: Final = Path("/run/gost-thread")
SYSTEM_SYSTEMD_DIR: Final = Path("/etc/systemd/system")
PROJECT_DIR: Final = Path(__file__).resolve().parents[3]

_MINER_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class PathLayoutError(ValueError):
    """Base error for invalid application path configuration."""


class InvalidPathError(PathLayoutError):
    """Raised when a configured path is unsafe or malformed."""


class PathOutsideRootError(PathLayoutError):
    """Raised when a child path escapes its declared application root."""


class AppScope(StrEnum):
    """Select user-owned or system-wide platform directories."""

    USER = "user"
    SYSTEM = "system"

    @classmethod
    def parse(cls, value: str | AppScope) -> AppScope:
        if isinstance(value, cls):
            return value
        try:
            return cls(value)
        except ValueError as exc:
            choices = ", ".join(item.value for item in cls)
            raise PathLayoutError(
                f"Invalid path scope {value!r}; expected one of: {choices}"
            ) from exc


class DirectoryKind(StrEnum):
    """Named application directories available through ``PathLayout``."""

    CONFIG = "config"
    DATA = "data"
    CACHE = "cache"
    STATE = "state"
    LOG = "log"
    RUNTIME = "runtime"
    MINERS = "miners"
    DOWNLOADS = "downloads"
    ARTIFACTS = "artifacts"
    LOCKS = "locks"
    BACKUPS = "backups"


class FileKind(StrEnum):
    """Named application files available through ``PathLayout``."""

    CONFIG = "config"
    MINERS_CATALOG = "miners_catalog"
    GATEWAY_DB = "gateway_db"
    NODE_AUTH = "node_auth"
    RUNTIME_STATE = "runtime_state"


class PathLayout:
    """Resolve every application-owned directory and file.

    ``scope="user"`` uses ``platformdirs.user_*`` paths. ``scope="system"``
    uses ``platformdirs.site_*`` paths and never depends on the current user's
    home directory.
    """

    def __init__(
        self,
        scope: AppScope | str = AppScope.USER,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        data_dir: str | os.PathLike[str] | None = None,
        cache_dir: str | os.PathLike[str] | None = None,
        state_dir: str | os.PathLike[str] | None = None,
        log_dir: str | os.PathLike[str] | None = None,
        runtime_dir: str | os.PathLike[str] | None = None,
        miners_dir: str | os.PathLike[str] | None = None,
        config_file: str | os.PathLike[str] | None = None,
        miners_catalog_file: str | os.PathLike[str] | None = None,
        gateway_db: str | os.PathLike[str] | None = None,
        node_auth_file: str | os.PathLike[str] | None = None,
        runtime_state_file: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
    ) -> None:
        self.scope = AppScope.parse(scope)
        self._platform_dirs = PlatformDirs(
            APP_NAME,
            appauthor=False,
            multipath=False,
            opinion=True,
        )

        defaults = self._platform_defaults()
        self.config_dir = self._resolve_directory(
            config_dir if config_dir is not None else defaults["config"],
            "config_dir",
        )
        self.data_dir = self._resolve_directory(
            data_dir if data_dir is not None else defaults["data"],
            "data_dir",
        )
        self.cache_dir = self._resolve_directory(
            cache_dir if cache_dir is not None else defaults["cache"],
            "cache_dir",
        )
        self.state_dir = self._resolve_directory(
            state_dir if state_dir is not None else defaults["state"],
            "state_dir",
        )
        self.log_dir = self._resolve_directory(
            log_dir if log_dir is not None else defaults["log"],
            "log_dir",
        )
        self.runtime_dir = self._resolve_directory(
            runtime_dir if runtime_dir is not None else defaults["runtime"],
            "runtime_dir",
        )
        self.miners_dir = self._resolve_directory(
            miners_dir if miners_dir is not None else self.data_dir / "miners",
            "miners_dir",
        )

        self.downloads_dir = self.safe_join(self.cache_dir, "miners", "downloads")
        self.artifacts_dir = self.safe_join(self.cache_dir, "miners", "artifacts")
        self.locks_dir = self.safe_join(self.state_dir, "locks")
        self.backups_dir = self.safe_join(self.state_dir, "backups")

        self.config_file = self._resolve_file(
            config_file
            if config_file is not None
            else self.safe_join(self.config_dir, CONFIG_FILE_NAME),
            "config_file",
        )
        self.miners_catalog_file = self._resolve_file(
            miners_catalog_file
            if miners_catalog_file is not None
            else self.safe_join(self.config_dir, MINERS_CATALOG_FILE_NAME),
            "miners_catalog_file",
        )
        self.gateway_db = self._resolve_file(
            gateway_db
            if gateway_db is not None
            else self.safe_join(self.state_dir, GATEWAY_DB_FILE_NAME),
            "gateway_db",
        )
        self.node_auth_file = self._resolve_file(
            node_auth_file
            if node_auth_file is not None
            else self.safe_join(self.config_dir, NODE_AUTH_FILE_NAME),
            "node_auth_file",
        )
        self.runtime_state_file = self._resolve_file(
            runtime_state_file
            if runtime_state_file is not None
            else self.safe_join(self.config_dir, RUNTIME_STATE_FILE_NAME),
            "runtime_state_file",
        )
        self.project_dir = self._resolve_directory(
            project_dir if project_dir is not None else PROJECT_DIR,
            "project_dir",
        )
        self.template_dir = self.project_dir
        self.config_template_dir = self.safe_join(
            self.project_dir,
            "configs",
        )
        self.systemd_template_dir = self.safe_join(
            self.project_dir,
            "systemd",
        )
        self.systemd_dir = self._resolve_directory(
            systemd_dir
            if systemd_dir is not None
            else (
                SYSTEM_SYSTEMD_DIR
                if self.scope is AppScope.SYSTEM
                else self.safe_join(
                    Path(self._platform_dirs.user_config_dir),
                    "systemd",
                    "user",
                )
            ),
            "systemd_dir",
        )

        self._directories = {
            DirectoryKind.CONFIG: self.config_dir,
            DirectoryKind.DATA: self.data_dir,
            DirectoryKind.CACHE: self.cache_dir,
            DirectoryKind.STATE: self.state_dir,
            DirectoryKind.LOG: self.log_dir,
            DirectoryKind.RUNTIME: self.runtime_dir,
            DirectoryKind.MINERS: self.miners_dir,
            DirectoryKind.DOWNLOADS: self.downloads_dir,
            DirectoryKind.ARTIFACTS: self.artifacts_dir,
            DirectoryKind.LOCKS: self.locks_dir,
            DirectoryKind.BACKUPS: self.backups_dir,
        }
        self._files = {
            FileKind.CONFIG: self.config_file,
            FileKind.MINERS_CATALOG: self.miners_catalog_file,
            FileKind.GATEWAY_DB: self.gateway_db,
            FileKind.NODE_AUTH: self.node_auth_file,
            FileKind.RUNTIME_STATE: self.runtime_state_file,
        }

    @classmethod
    def current(
        cls,
        *,
        scope: AppScope | str | None = None,
        environ: Mapping[str, str] | None = None,
        euid: int | None = None,
    ) -> PathLayout:
        """Resolve the process layout without any CLI path configuration.

        Root processes use system paths and ordinary users use user paths.
        Environment path overrides remain available as a compatibility and
        test seam, but they are parsed only here.
        """

        values = os.environ if environ is None else environ
        selected_scope = scope
        if selected_scope is None:
            selected_scope = values.get("GOST_THREAD_SCOPE")
        if selected_scope is None:
            effective_uid = (
                getattr(os, "geteuid", lambda: 1)()
                if euid is None
                else euid
            )
            selected_scope = (
                AppScope.SYSTEM if effective_uid == 0 else AppScope.USER
            )

        miners_dir = _environment_path(values, "GOST_THREAD_MINERS_DIR")
        if miners_dir is None:
            miners_dir = _environment_path(values, "PEARL_MINERS_DIR")

        miners_catalog_file = _environment_path(
            values,
            "GOST_THREAD_MINERS_CATALOG_FILE",
        )
        if miners_catalog_file is None:
            miners_catalog_file = _environment_path(
                values,
                "GOST_THREAD_MINERS_FILE",
            )

        return cls(
            scope=selected_scope,
            config_dir=_environment_path(values, "GOST_THREAD_CONFIG_DIR"),
            data_dir=_environment_path(values, "GOST_THREAD_DATA_DIR"),
            cache_dir=_environment_path(values, "GOST_THREAD_CACHE_DIR"),
            state_dir=_environment_path(values, "GOST_THREAD_STATE_DIR"),
            log_dir=_environment_path(values, "GOST_THREAD_LOG_DIR"),
            runtime_dir=_environment_path(values, "GOST_THREAD_RUNTIME_DIR"),
            miners_dir=miners_dir,
            config_file=_environment_path(values, "GOST_THREAD_CONFIG_FILE"),
            miners_catalog_file=miners_catalog_file,
            gateway_db=_environment_path(values, "GOST_THREAD_GATEWAY_DB"),
            node_auth_file=_environment_path(
                values,
                "GOST_THREAD_NODE_AUTH_FILE",
            ),
            runtime_state_file=_environment_path(
                values,
                "GOST_THREAD_RUNTIME_STATE_FILE",
            ),
            project_dir=_environment_path(values, "GOST_THREAD_PROJECT_DIR"),
            systemd_dir=_environment_path(values, "GOST_THREAD_SYSTEMD_DIR"),
        )

    @classmethod
    def from_environment(
        cls,
        *,
        scope: AppScope | str | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> PathLayout:
        """Compatibility alias for the centralized current layout resolver."""

        return cls.current(scope=scope, environ=environ)

    @classmethod
    def system(cls) -> PathLayout:
        """Return the system deployment layout without user path overrides."""

        return cls(scope=AppScope.SYSTEM)

    def _platform_defaults(self) -> dict[str, Path]:
        if self.scope is AppScope.SYSTEM:
            return {
                "config": DEPLOYMENT_CONFIG_DIR,
                "data": SYSTEM_DATA_DIR,
                "cache": SYSTEM_CACHE_DIR,
                "state": SYSTEM_STATE_DIR,
                "log": SYSTEM_LOG_DIR,
                "runtime": SYSTEM_RUNTIME_DIR,
            }
        return {
            "config": Path(self._platform_dirs.user_config_dir),
            "data": Path(self._platform_dirs.user_data_dir),
            "cache": Path(self._platform_dirs.user_cache_dir),
            "state": Path(self._platform_dirs.user_state_dir),
            "log": Path(self._platform_dirs.user_log_dir),
            "runtime": Path(self._platform_dirs.user_runtime_dir),
        }

    @staticmethod
    def _resolve_directory(
        value: str | os.PathLike[str],
        label: str,
    ) -> Path:
        path = _absolute_path(value, label)
        if path.parent == path:
            raise InvalidPathError(f"{label} must not be the filesystem root: {path}")
        return path

    @staticmethod
    def _resolve_file(
        value: str | os.PathLike[str],
        label: str,
    ) -> Path:
        path = _absolute_path(value, label)
        if path.parent == path:
            raise InvalidPathError(f"{label} must not be the filesystem root: {path}")
        return path

    @staticmethod
    def safe_join(root: Path, *parts: str | os.PathLike[str]) -> Path:
        """Join a path and guarantee it remains inside ``root``.

        Resolving the candidate also catches existing symlink components that
        point outside the root.
        """

        resolved_root = _absolute_path(root, "path root")
        candidate = resolved_root.joinpath(*parts).resolve(strict=False)
        try:
            candidate.relative_to(resolved_root)
        except ValueError as exc:
            raise PathOutsideRootError(
                f"Path {candidate} escapes application root {resolved_root}"
            ) from exc
        return candidate

    def directory(
        self,
        kind: DirectoryKind | str,
        *parts: str | os.PathLike[str],
    ) -> Path:
        """Return a managed directory, optionally with a safe child path."""

        try:
            normalized = DirectoryKind(kind)
        except ValueError as exc:
            raise PathLayoutError(f"Unknown directory kind: {kind!r}") from exc
        return self.safe_join(self._directories[normalized], *parts)

    def file(self, kind: FileKind | str) -> Path:
        """Return a managed file path."""

        try:
            normalized = FileKind(kind)
        except ValueError as exc:
            raise PathLayoutError(f"Unknown file kind: {kind!r}") from exc
        return self._files[normalized]

    def miner_workdir(self, miner_id: str) -> Path:
        """Return the installation directory for one miner."""

        if not _MINER_ID_RE.fullmatch(miner_id):
            raise PathLayoutError(f"Invalid miner id: {miner_id!r}")
        return self.safe_join(self.miners_dir, miner_id)

    def miner_binary(
        self,
        miner_id: str,
        binary_name: str,
    ) -> Path:
        """Return a miner executable path within its managed work directory."""

        binary_path = Path(binary_name)
        if (
            binary_name in {"", ".", ".."}
            or binary_path.is_absolute()
            or len(binary_path.parts) != 1
            or binary_path.name != binary_name
        ):
            raise PathLayoutError(f"Invalid miner binary name: {binary_name!r}")
        return self.safe_join(self.miner_workdir(miner_id), binary_name)

    def miner_download_dir(self, miner_id: str) -> Path:
        """Return a per-miner download staging directory."""

        if not _MINER_ID_RE.fullmatch(miner_id):
            raise PathLayoutError(f"Invalid miner id: {miner_id!r}")
        return self.safe_join(self.downloads_dir, miner_id)

    def miner_artifact_dir(self, miner_id: str, digest: str) -> Path:
        """Return the immutable cache directory for one miner artifact."""

        if not _MINER_ID_RE.fullmatch(miner_id):
            raise PathLayoutError(f"Invalid miner id: {miner_id!r}")
        if re.fullmatch(r"[0-9a-f]{64}", digest) is None:
            raise PathLayoutError(f"Invalid artifact digest: {digest!r}")
        return self.safe_join(
            self.artifacts_dir,
            miner_id,
            digest[:2],
            digest,
        )

    def ensure_directories(self, *, mode: int = 0o700) -> None:
        """Create all managed directories using private permissions."""

        if mode & 0o777 != mode:
            raise InvalidPathError(f"Invalid directory mode: {mode:#o}")
        for kind in DirectoryKind:
            self._directories[kind].mkdir(parents=True, mode=mode, exist_ok=True)

    def as_dict(self) -> dict[str, str]:
        """Return stable, non-secret paths for diagnostics and CLI output."""

        result = {
            f"directory.{kind.value}": str(path)
            for kind, path in self._directories.items()
        }
        result.update(
            {
                f"file.{kind.value}": str(path)
                for kind, path in self._files.items()
            }
        )
        return result

    def with_config_file(self, config_file: str | os.PathLike[str]) -> PathLayout:
        """Return this layout with one explicitly selected config file."""

        selected = Path(config_file).expanduser()
        if not selected.is_absolute():
            selected = Path.cwd() / selected
        selected = selected.resolve(strict=False)
        selected_config_dir = selected.parent
        return PathLayout(
            scope=self.scope,
            config_dir=selected_config_dir,
            data_dir=self.data_dir,
            cache_dir=self.cache_dir,
            state_dir=self.state_dir,
            log_dir=self.log_dir,
            runtime_dir=self.runtime_dir,
            miners_dir=self.miners_dir,
            config_file=selected,
            miners_catalog_file=(
                selected_config_dir / self.miners_catalog_file.name
            ),
            gateway_db=self.gateway_db,
            node_auth_file=(
                selected_config_dir / self.node_auth_file.name
            ),
            runtime_state_file=(
                selected_config_dir / self.runtime_state_file.name
            ),
            project_dir=self.project_dir,
            systemd_dir=self.systemd_dir,
        )


def deployment_config_dir(
    config_dir: str | os.PathLike[str] | None = None,
    *,
    environ: Mapping[str, str] | None = None,
) -> Path:
    """Resolve the deployment config directory without requiring CLI input."""

    values = os.environ if environ is None else environ
    if config_dir is not None:
        return _absolute_path(config_dir, "config_dir")
    configured = _environment_path(values, "GOST_THREAD_CONFIG_DIR")
    if configured is not None:
        return _absolute_path(configured, "GOST_THREAD_CONFIG_DIR")
    return DEPLOYMENT_CONFIG_DIR.resolve(strict=False)


def _environment_path(
    environ: Mapping[str, str],
    name: str,
) -> str | None:
    value = environ.get(name)
    if value is None:
        return None
    if not value.strip():
        raise InvalidPathError(f"{name} must not be empty")
    return value


def _absolute_path(value: str | os.PathLike[str], label: str) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise InvalidPathError(f"{label} must be absolute: {path}")
    return path.resolve(strict=False)
