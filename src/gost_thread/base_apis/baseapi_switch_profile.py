"""Safely switch the active Pearl pool/miner profile.

This is the Python equivalent of ``scripts/switch_profile.sh``.  It reads the
legacy shell environment files without executing them, validates the selected
pool/miner pair, builds the literal miner argv, and atomically updates the
generated ``client.env`` and ``miner.env`` runtime files.
"""

from __future__ import annotations

import argparse
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from gost_thread.base_utils.config_store import ConfigStore
from gost_thread.base_utils.paths import PathLayout
from gost_thread.base_apis.baseapi_install_gost import BaseApiInstallGost
from gost_thread.base_apis.baseapi_install_miners import BaseApiInstallMiners
from gost_thread.base_apis.baseapi_profiles import (
    PROFILE_SPECS,
    get_miner_gpu_arguments,
    validate_profile_miners,
    validate_profile_names,
)
from gost_thread.config import (
    AppConfig,
    ConfigError,
    MinerCatalog,
    load_app_config,
    load_miner_catalog,
    runtime_document,
)

DEFAULT_CONFIG_DIR: Final = Path("/etc/gost-thread")
DEFAULT_CONFIG_FILE_MODE: Final = 0o644
DEFAULT_CONFIG_DIRECTORY_MODE: Final = 0o755
DEFAULT_COMMAND_TIMEOUT_SECONDS: Final = 5.0

_IDENTIFIER_RE: Final = re.compile(r"^[A-Za-z0-9_-]+$")
_ASSIGNMENT_RE: Final = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
_UNSET_RE: Final = re.compile(r"^unset[ \t]+([A-Za-z_][A-Za-z0-9_]*)[ \t]*$")
_VARIABLE_RE: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_PARAMETER_RE: Final = re.compile(
    r"^([A-Za-z_][A-Za-z0-9_]*)(?:(:-|-)(.*))?$",
    re.S,
)


class ProfileSwitchError(RuntimeError):
    """Base error for profile parsing and switching failures."""


class ProfileConfigError(ProfileSwitchError):
    """Raised when a legacy profile or miner config is invalid."""


class UnknownProfileError(ProfileSwitchError):
    """Raised when the selected pool or miner is unknown or unsupported."""


class ProfilePermissionError(ProfileSwitchError, PermissionError):
    """Raised when system config is modified without root privileges."""


class ProfileCommandError(ProfileSwitchError):
    """Raised when a related systemctl or KRig command fails."""


@dataclass(frozen=True, slots=True)
class ProfileSwitchResult:
    """JSON-serializable result of one successful profile switch."""

    pool: str
    miner: str
    target_host: str
    target_port: str
    local_forward: str
    miner_bin: str
    miner_workdir: str
    miner_args: tuple[str, ...]
    client_config_file: Path
    miner_config_file: Path
    restored_profile_values: tuple[str, ...] = ()
    krig_redirect_action: str | None = None
    services_restarted: tuple[str, ...] = ()
    restored_config_files: tuple[Path, ...] = ()

    @property
    def succeeded(self) -> bool:
        return True

    def to_dict(self) -> dict[str, Any]:
        return {
            "succeeded": self.succeeded,
            "pool": self.pool,
            "miner": self.miner,
            "target_host": self.target_host,
            "target_port": self.target_port,
            "local_forward": self.local_forward,
            "miner_bin": self.miner_bin,
            "miner_workdir": self.miner_workdir,
            "miner_args": list(self.miner_args),
            "client_config_file": str(self.client_config_file),
            "miner_config_file": str(self.miner_config_file),
            "restored_profile_values": list(self.restored_profile_values),
            "krig_redirect_action": self.krig_redirect_action,
            "services_restarted": list(self.services_restarted),
            "restored_config_files": [
                str(path) for path in self.restored_config_files
            ],
        }


@dataclass(frozen=True, slots=True)
class ProfileSummary:
    """Read-only metadata for one configured pool profile."""

    name: str
    target_host: str
    target_port: str
    default_miner: str
    supported_miners: tuple[str, ...]

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "target_host": self.target_host,
            "target_port": self.target_port,
            "default_miner": self.default_miner,
            "supported_miners": list(self.supported_miners),
        }


@dataclass(frozen=True, slots=True)
class ProfileValidationIssue:
    """One read-only profile validation problem."""

    profile: str
    field: str
    message: str

    def to_dict(self) -> dict[str, str]:
        return {
            "profile": self.profile,
            "field": self.field,
            "message": self.message,
        }


@dataclass(frozen=True, slots=True)
class ProfileValidationResult:
    """Result of validating the configured pool catalog without writing files."""

    profiles_file: Path
    profiles: tuple[ProfileSummary, ...]
    issues: tuple[ProfileValidationIssue, ...]

    @property
    def valid(self) -> bool:
        return not self.issues

    def to_dict(self) -> dict[str, Any]:
        return {
            "profiles_file": str(self.profiles_file),
            "profiles": [profile.to_dict() for profile in self.profiles],
            "issues": [issue.to_dict() for issue in self.issues],
            "valid": self.valid,
        }


@dataclass(slots=True)
class _EnvState:
    """Parsed scalar and indexed-array assignments from legacy env files."""

    environment: dict[str, str]
    arrays: dict[str, tuple[str, ...]]

    @classmethod
    def from_environment(
        cls,
        environment: Mapping[str, str] | None,
    ) -> _EnvState:
        return cls(
            environment=dict(os.environ if environment is None else environment),
            arrays={},
        )

    def load(self, path: Path) -> None:
        try:
            text = path.read_text(encoding="utf-8")
        except FileNotFoundError as exc:
            raise ProfileConfigError(f"Config file not found: {path}") from exc
        except OSError as exc:
            raise ProfileConfigError(
                f"Unable to read config file {path}: {exc}"
            ) from exc
        self.load_text(text, path)

    def load_text(self, text: str, path: Path) -> None:
        lines = text.splitlines(keepends=True)
        index = 0
        while index < len(lines):
            line_number = index + 1
            line = lines[index]
            stripped = line.strip()
            index += 1

            if not stripped or stripped.startswith("#"):
                continue

            unset_match = _UNSET_RE.fullmatch(stripped)
            if unset_match is not None:
                key = unset_match.group(1)
                self.environment.pop(key, None)
                self.arrays.pop(key, None)
                continue

            assignment = _ASSIGNMENT_RE.fullmatch(line.rstrip("\r\n"))
            if assignment is None:
                raise ProfileConfigError(
                    f"{path}:{line_number}: unsupported shell syntax"
                )

            key = assignment.group(1)
            value = assignment.group(2)
            if value.lstrip().startswith("("):
                if value != value.lstrip():
                    raise ProfileConfigError(
                        f"{path}:{line_number}: invalid array assignment"
                    )
                body, index = _collect_array_body(
                    value,
                    lines,
                    index,
                    path,
                    line_number,
                )
                elements = _parse_shell_words(
                    body,
                    self,
                    path,
                    line_number,
                )
                self.environment.pop(key, None)
                self.arrays[key] = tuple(elements)
                continue

            words = _parse_shell_words(
                value,
                self,
                path,
                line_number,
            )
            if len(words) > 1:
                raise ProfileConfigError(
                    f"{path}:{line_number}: scalar assignment contains "
                    "multiple words; quote the value"
                )
            self.arrays.pop(key, None)
            self.environment[key] = words[0] if words else ""

    def scalar(self, key: str, default: str = "") -> str:
        if key in self.arrays:
            raise ProfileConfigError(
                f"{key} must be a scalar, not a shell array"
            )
        return self.environment.get(key, default)

    def array(self, key: str) -> tuple[str, ...] | None:
        return self.arrays.get(key)


def _collect_array_body(
    initial: str,
    lines: Sequence[str],
    next_index: int,
    path: Path,
    line_number: int,
) -> tuple[str, int]:
    """Collect a complete ``KEY=(...)`` body while respecting shell quotes."""

    source = initial
    index = next_index
    depth = 0
    quote: str | None = None
    escaped = False
    body_start = 1
    position = 0

    while True:
        while position < len(source):
            character = source[position]
            if escaped:
                escaped = False
                position += 1
                continue
            if quote == "'":
                if character == "'":
                    quote = None
                position += 1
                continue
            if quote == '"':
                if character == "\\":
                    escaped = True
                elif character == '"':
                    quote = None
                position += 1
                continue
            if character in {"'", '"'}:
                quote = character
            elif character == "\\":
                escaped = True
            elif character == "#" and (
                position == 0 or source[position - 1].isspace()
            ):
                newline = source.find("\n", position + 1)
                if newline == -1:
                    position = len(source)
                    continue
                position = newline + 1
                continue
            elif character == "(":
                depth += 1
            elif character == ")":
                depth -= 1
                if depth == 0:
                    trailing = source[position + 1 :].strip()
                    if trailing and not trailing.startswith("#"):
                        raise ProfileConfigError(
                            f"{path}:{line_number}: unexpected text after array"
                        )
                    return source[body_start:position], index
            position += 1

        if index >= len(lines):
            raise ProfileConfigError(
                f"{path}:{line_number}: unterminated array assignment"
            )
        source += lines[index]
        index += 1


def _parse_shell_words(
    source: str,
    state: _EnvState,
    path: Path,
    line_number: int,
) -> list[str]:
    """Parse shell-like words without evaluation, glob expansion, or execution."""

    words: list[str] = []
    buffer: list[str] = []
    started = False
    index = 0

    while index < len(source):
        character = source[index]

        if character in " \t\r\n":
            if started:
                words.append("".join(buffer))
                buffer = []
                started = False
            index += 1
            continue

        if character == "#":
            if not started:
                newline = source.find("\n", index)
                if newline == -1:
                    break
                index = newline + 1
                continue

        if character == "\\":
            started = True
            if index + 1 >= len(source):
                buffer.append("\\")
                index += 1
            elif source[index + 1] == "\n":
                index += 2
            else:
                buffer.append(source[index + 1])
                index += 2
            continue

        if character == "'":
            started = True
            end = source.find("'", index + 1)
            if end == -1:
                raise ProfileConfigError(
                    f"{path}:{line_number}: unterminated single quote"
                )
            buffer.append(source[index + 1 : end])
            index = end + 1
            continue

        if character == '"':
            started = True
            index = _parse_double_quoted(
                source,
                index + 1,
                buffer,
                state,
                path,
                line_number,
            )
            continue

        if character == "`":
            raise ProfileConfigError(
                f"{path}:{line_number}: command substitution is not supported"
            )

        if character == "$":
            if index + 1 < len(source) and source[index + 1] == "(":
                raise ProfileConfigError(
                    f"{path}:{line_number}: command substitution is not supported"
                )
            started = True
            expanded, index = _expand_variable(
                source,
                index,
                state,
                path,
                line_number,
            )
            buffer.append(expanded)
            continue

        started = True
        buffer.append(character)
        index += 1

    if started:
        words.append("".join(buffer))
    return words


def _parse_double_quoted(
    source: str,
    index: int,
    buffer: list[str],
    state: _EnvState,
    path: Path,
    line_number: int,
) -> int:
    while index < len(source):
        character = source[index]
        if character == '"':
            return index + 1
        if character == "\\":
            if index + 1 >= len(source):
                buffer.append("\\")
                return index + 1
            following = source[index + 1]
            if following == "\n":
                index += 2
                continue
            if following in {'"', "\\", "$", "`"}:
                buffer.append(following)
            else:
                buffer.extend(("\\", following))
            index += 2
            continue
        if character == "`":
            raise ProfileConfigError(
                f"{path}:{line_number}: command substitution is not supported"
            )
        if character == "$":
            if index + 1 < len(source) and source[index + 1] == "(":
                raise ProfileConfigError(
                    f"{path}:{line_number}: command substitution is not supported"
                )
            expanded, index = _expand_variable(
                source,
                index,
                state,
                path,
                line_number,
            )
            buffer.append(expanded)
            continue
        buffer.append(character)
        index += 1

    raise ProfileConfigError(
        f"{path}:{line_number}: unterminated double quote"
    )


def _expand_variable(
    source: str,
    index: int,
    state: _EnvState,
    path: Path,
    line_number: int,
) -> tuple[str, int]:
    assert source[index] == "$"
    if index + 1 >= len(source):
        return "$", index + 1

    if source[index + 1] == "{":
        end = source.find("}", index + 2)
        if end == -1:
            raise ProfileConfigError(
                f"{path}:{line_number}: unterminated variable expansion"
            )
        expression = source[index + 2 : end]
        match = _PARAMETER_RE.fullmatch(expression)
        if match is None:
            raise ProfileConfigError(
                f"{path}:{line_number}: unsupported variable expansion "
                f"${{{expression}}}"
            )
        name, operator, fallback = match.groups()
        value = state.environment.get(name)
        if value is None:
            if operator is None:
                raise ProfileConfigError(
                    f"{path}:{line_number}: undefined variable {name}"
                )
            value = fallback or ""
        elif operator == ":-" and not value:
            value = fallback or ""
        return value, end + 1

    match = _VARIABLE_RE.match(source, index + 1)
    if match is None:
        return "$", index + 1
    name = match.group(0)
    if name not in state.environment:
        raise ProfileConfigError(
            f"{path}:{line_number}: undefined variable {name}"
        )
    return state.environment[name], match.end()


def _config_prefix(value: str) -> str:
    return value.upper().replace("-", "_")


def _default_project_dir(environment: Mapping[str, str]) -> Path:
    configured = environment.get("GOST_THREAD_PROJECT_DIR")
    candidates = [
        Path(configured) if configured else None,
        Path(__file__).resolve().parents[3],
        Path.cwd(),
    ]
    for candidate in candidates:
        if candidate is not None and (candidate / "configs/config.toml").is_file():
            return candidate
    return Path(__file__).resolve().parents[3]


def _validate_identifier(label: str, value: str) -> str:
    if not value or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ProfileConfigError(f"Invalid {label} name: {value}")
    return value


def _contains_word(words: str, wanted: str) -> bool:
    return wanted in words.split()


class BaseApiSwitchProfile:
    """Validate and activate one code-defined profile from TOML configuration."""

    def __init__(
        self,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        config_file: str | os.PathLike[str] | None = None,
        miners_catalog_file: str | os.PathLike[str] | None = None,
        runtime_file: str | os.PathLike[str] | None = None,
        restart_services: bool | None = None,
        systemctl_command: str | Sequence[str] | None = None,
        manage_krig_redirect: bool | None = None,
        krig_redirect_script: str | os.PathLike[str] | None = None,
        krig_redirect_fallback: str | os.PathLike[str] | None = None,
        command_runner: Any | None = None,
        environ: Mapping[str, str] | None = None,
        require_root: bool = True,
    ) -> None:
        environment = dict(os.environ if environ is None else environ)
        selected_config_dir = Path(
            config_dir
            if config_dir is not None
            else environment.get(
                "GOST_THREAD_CONFIG_DIR",
                str(DEFAULT_CONFIG_DIR),
            )
        )
        selected_project_dir = Path(
            project_dir
            if project_dir is not None
            else _default_project_dir(environment)
        )

        self.config_dir = selected_config_dir
        self.project_dir = selected_project_dir
        self.config_file = Path(
            config_file
            if config_file is not None
            else selected_config_dir / "config.toml"
        )
        self.miners_catalog_file = Path(
            miners_catalog_file
            if miners_catalog_file is not None
            else selected_config_dir / "miners.toml"
        )
        self.runtime_file = Path(
            runtime_file
            if runtime_file is not None
            else selected_config_dir / "runtime.toml"
        )
        self.environment = environment
        self.restart_services = (
            environment.get("GOST_THREAD_RESTART_SERVICES", "1") == "1"
            if restart_services is None
            else restart_services
        )
        configured_systemctl = (
            environment.get("GOST_THREAD_SYSTEMCTL", "systemctl")
            if systemctl_command is None
            else systemctl_command
        )
        if isinstance(configured_systemctl, str):
            systemctl_parts = tuple(shlex.split(configured_systemctl))
        else:
            systemctl_parts = tuple(str(part) for part in configured_systemctl)
        if not systemctl_parts:
            raise ValueError("systemctl command must not be empty")
        self.systemctl_command = systemctl_parts
        if manage_krig_redirect is None:
            if "GOST_THREAD_MANAGE_KRIG_REDIRECT" in environment:
                manage_krig_redirect = (
                    environment["GOST_THREAD_MANAGE_KRIG_REDIRECT"] == "1"
                )
            else:
                manage_krig_redirect = (
                    selected_config_dir == DEFAULT_CONFIG_DIR
                )
        self.manage_krig_redirect = manage_krig_redirect
        self.krig_redirect_script = Path(
            krig_redirect_script
            if krig_redirect_script is not None
            else environment.get(
                "GOST_THREAD_KRIG_REDIRECT_SCRIPT",
                str(selected_project_dir / "scripts/krig_gost_redirect.sh"),
            )
        )
        self.krig_redirect_fallback = Path(
            krig_redirect_fallback
            if krig_redirect_fallback is not None
            else environment.get(
                "GOST_THREAD_KRIG_REDIRECT_FALLBACK",
                "/usr/local/lib/gost-thread/krig-gost-redirect",
            )
        )
        self._command_runner = command_runner or subprocess.run
        self.require_root = require_root

    def list_profiles(self) -> tuple[ProfileSummary, ...]:
        """Return configured pools without restoring or changing config files."""

        state = self._read_profile_state()
        return self._profile_summaries(state)

    def get_profile(self, pool: str) -> ProfileSummary:
        """Return one configured pool without changing the active profile."""

        pool = _validate_identifier("pool", pool)
        profiles = self.list_profiles()
        for profile in profiles:
            if profile.name == pool:
                return profile
        available = ", ".join(profile.name for profile in profiles) or "none"
        raise UnknownProfileError(
            f"Unknown pool: {pool}. Available pools: {available}"
        )

    def validate_profiles(self) -> ProfileValidationResult:
        """Validate the pool catalog without writing or activating a profile."""

        profiles = self.list_profiles()
        issues: list[ProfileValidationIssue] = []
        for profile in profiles:
            if not profile.target_host:
                issues.append(
                    ProfileValidationIssue(
                        profile.name,
                        "target_host",
                        "target host is empty",
                    )
                )
            try:
                port = int(profile.target_port)
            except (TypeError, ValueError):
                issues.append(
                    ProfileValidationIssue(
                        profile.name,
                        "target_port",
                        f"port is not an integer: {profile.target_port!r}",
                    )
                )
            else:
                if not 1 <= port <= 65535:
                    issues.append(
                        ProfileValidationIssue(
                            profile.name,
                            "target_port",
                            f"port is outside 1-65535: {port}",
                        )
                    )

            if not profile.default_miner:
                issues.append(
                    ProfileValidationIssue(
                        profile.name,
                        "default_miner",
                        "default miner is empty",
                    )
                )
            elif profile.default_miner not in profile.supported_miners:
                issues.append(
                    ProfileValidationIssue(
                        profile.name,
                        "default_miner",
                        "default miner is not listed in supported miners",
                    )
                )
            if not profile.supported_miners:
                issues.append(
                    ProfileValidationIssue(
                        profile.name,
                        "supported_miners",
                        "supported miners list is empty",
                    )
                )

        return ProfileValidationResult(
            profiles_file=self.config_file,
            profiles=profiles,
            issues=tuple(issues),
        )

    def switch(
        self,
        pool: str,
        *,
        miner: str | None = None,
        miner_args: Sequence[str] = (),
    ) -> ProfileSwitchResult:
        """Switch to ``pool``/``miner`` and update generated runtime configs."""

        pool = _validate_identifier("pool", pool)
        if miner is not None:
            miner = _validate_identifier("miner", miner)
        if self.require_root and self._needs_root():
            raise ProfilePermissionError(
                "Please run as root when using /etc/gost-thread"
            )

        app_config, _miner_catalog, state = self._read_toml_state()
        self._apply_api_miner_paths(state)
        self._apply_code_profile_specs(state)

        pool_prefix = _config_prefix(pool)
        target_host = state.scalar(f"{pool_prefix}_TARGET_HOST")
        target_port = state.scalar(f"{pool_prefix}_TARGET_PORT")
        default_miner = state.scalar(f"{pool_prefix}_DEFAULT_MINER")
        supported_miners = state.scalar(f"{pool_prefix}_SUPPORTED_MINERS")
        wallet = state.scalar(f"{pool_prefix}_WALLET")
        password = state.scalar(f"{pool_prefix}_PASSWORD")

        if not target_host:
            available = self._available_pools(state)
            detail = ", ".join(available) if available else "none"
            raise UnknownProfileError(
                f"Unknown pool: {pool}. Available pools: {detail}"
            )
        if not target_port:
            raise ProfileConfigError(
                f"Missing profiles.{pool}.target_port in {self.config_file}"
            )

        miner = miner or default_miner
        if not miner:
            raise ProfileConfigError(
                f"Missing code-defined default miner for {pool}"
            )
        miner = _validate_identifier("miner", miner)

        registered_miners = state.scalar("MINER_IDS").split()
        if miner not in registered_miners:
            raise UnknownProfileError(
                f"Unknown miner: {miner}. Available miners: "
                f"{', '.join(sorted(registered_miners)) or 'none'}"
            )
        if not _contains_word(supported_miners, miner):
            raise UnknownProfileError(
                f"Unsupported pool/miner combination: {pool}/{miner}. "
                f"Supported miners for {pool}: "
                f"{supported_miners.strip() or 'none'}"
            )

        miner_prefix = _config_prefix(miner)
        miner_bin = state.scalar(f"{miner_prefix}_BIN")
        miner_workdir = state.scalar(f"{miner_prefix}_WORKDIR")
        miner_target_host = state.scalar(
            f"{pool_prefix}_{miner_prefix}_TARGET_HOST"
        )
        miner_target_port = state.scalar(
            f"{pool_prefix}_{miner_prefix}_TARGET_PORT"
        )
        local_listen = state.scalar("LOCAL_LISTEN")
        worker = state.scalar("WORKER_NAME")
        wallet = wallet or state.scalar("WALLET_ADDRESS")
        password = password or "x"

        if not local_listen:
            raise ProfileConfigError(
                f"Missing profile_defaults.local_listen in {self.config_file}"
            )
        if not worker:
            raise ProfileConfigError(
                f"Missing profile_defaults.worker_name in {self.config_file}"
            )
        if not miner_bin:
            raise ProfileConfigError(
                f"Missing API-resolved miner binary for {miner}"
            )
        if not miner_workdir:
            raise ProfileConfigError(
                f"Missing API-resolved miner workdir for {miner}"
            )

        if miner_target_host or miner_target_port:
            if not miner_target_host:
                raise ProfileConfigError(
                    f"Missing {pool_prefix}_{miner_prefix}_TARGET_HOST "
                    f"in code profile metadata"
                )
            if not miner_target_port:
                raise ProfileConfigError(
                    f"Missing {pool_prefix}_{miner_prefix}_TARGET_PORT "
                    f"in code profile metadata"
                )
            target_host = miner_target_host
            target_port = miner_target_port

        if miner == "krig-miner":
            local_listen = f"tcp://127.0.0.1:{target_port}"

        local_address = self._local_address(local_listen)
        if (
            self.restart_services
            and self._service_exists("pearl-miner.service")
            and not os.access(miner_bin, os.X_OK)
        ):
            raise ProfileConfigError(
                f"Miner binary is not installed or is not executable: "
                f"{miner_bin}. Install it first."
            )

        built_args = self._build_miner_args(
            state,
            miner=miner,
            pool=pool,
            local_address=local_address,
            target_host=target_host,
            target_port=target_port,
            wallet=wallet,
            worker=worker,
            password=password,
            extra_args=tuple(miner_args),
        )

        client_values = self._toml_client_values(app_config)
        local_forward = f"{local_listen}/{target_host}:{target_port}"
        ConfigStore(
            config_file=self.runtime_file,
            backup_dir=self.runtime_file.parent / ".backups",
        ).write(
            runtime_document(
                active_pool=pool,
                active_miner=miner,
                miner_pool=local_listen,
                miner_args=built_args,
                client_user=client_values["GOST_USER"],
                client_password=client_values["GOST_PASSWORD"],
                client_local_forward=local_forward,
                client_remote_relay=client_values["REMOTE_RELAY"],
            )
        )

        krig_action = self._manage_krig_redirect(
            miner=miner,
            target_host=target_host,
            target_port=target_port,
        )
        restarted: list[str] = []
        if self.restart_services:
            for service in ("gost-client.service", "pearl-miner.service"):
                if self._service_exists(service):
                    self._run_checked(
                        (*self.systemctl_command, "restart", service),
                        label=f"restart {service}",
                    )
                    restarted.append(service)

        return ProfileSwitchResult(
            pool=pool,
            miner=miner,
            target_host=target_host,
            target_port=target_port,
            local_forward=local_forward,
            miner_bin=miner_bin,
            miner_workdir=miner_workdir,
            miner_args=built_args,
            client_config_file=self.config_file,
            miner_config_file=self.runtime_file,
            restored_profile_values=(),
            krig_redirect_action=krig_action,
            services_restarted=tuple(restarted),
            restored_config_files=(),
        )

    def _read_profile_state(self) -> _EnvState:
        _config, _catalog, state = self._read_toml_state()
        self._apply_code_profile_specs(state)
        return state

    @staticmethod
    def _profile_summaries(state: _EnvState) -> tuple[ProfileSummary, ...]:
        summaries: list[ProfileSummary] = []
        for pool in BaseApiSwitchProfile._available_pools(state):
            prefix = _config_prefix(pool)
            supported = tuple(
                item for item in state.scalar(
                    f"{prefix}_SUPPORTED_MINERS"
                ).split() if item
            )
            summaries.append(
                ProfileSummary(
                    name=pool,
                    target_host=state.scalar(f"{prefix}_TARGET_HOST"),
                    target_port=state.scalar(f"{prefix}_TARGET_PORT"),
                    default_miner=state.scalar(
                        f"{prefix}_DEFAULT_MINER"
                    ),
                    supported_miners=supported,
                )
            )
        return tuple(summaries)

    def _needs_root(self) -> bool:
        if os.name != "posix" or not hasattr(os, "geteuid"):
            return False
        try:
            same_path = self.config_dir.resolve(strict=False) == (
                DEFAULT_CONFIG_DIR.resolve(strict=False)
            )
        except OSError:
            same_path = self.config_dir == DEFAULT_CONFIG_DIR
        return same_path and os.geteuid() != 0

    def _read_toml_state(
        self,
    ) -> tuple[AppConfig, MinerCatalog, _EnvState]:
        try:
            config = load_app_config(self.config_file)
            catalog = load_miner_catalog(self.miners_catalog_file)
            validate_profile_names(dict(config.profiles))
            validate_profile_miners(
                {miner.miner_id for miner in catalog.miners}
            )
        except (ConfigError, ValueError) as exc:
            raise ProfileConfigError(str(exc)) from exc
        state = _EnvState.from_environment(self.environment)
        state.environment.update(
            {
                "DEFAULT_POOL": config.default_pool,
                "LOCAL_LISTEN": config.local_listen,
                "WORKER_NAME": config.worker_name,
                "WALLET_ADDRESS": config.wallet_address,
                "NOCKCHAIN_ADDRESS": config.non_chain_address,
                "MINER_IDS": " ".join(
                    miner.miner_id for miner in catalog.miners
                ),
            }
        )
        for miner in catalog.miners:
            prefix = _config_prefix(miner.miner_id)
            state.environment.pop(f"{prefix}_BIN", None)
            state.environment.pop(f"{prefix}_WORKDIR", None)
            state.environment.pop(f"{prefix}_LD_LIBRARY_PATH", None)
        for name, profile in config.profiles.items():
            prefix = _config_prefix(name)
            state.environment.update(
                {
                    f"{prefix}_TARGET_HOST": profile.target_host,
                    f"{prefix}_TARGET_PORT": str(profile.target_port),
                }
            )
        return config, catalog, state

    def _toml_client_values(self, config: AppConfig) -> dict[str, str]:
        gost_bin = BaseApiInstallGost(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            environ=self.environment,
            require_root=False,
        ).get_gost_bin_path(require_executable=False)
        return {
            "GOST_BIN": str(gost_bin),
            "GOST_USER": config.client.user,
            "GOST_PASSWORD": config.client.password,
            "REMOTE_RELAY": config.client.remote_relay,
        }

    def _apply_api_miner_paths(self, state: _EnvState) -> None:
        installer = BaseApiInstallMiners(
            layout=self._path_layout(),
        )
        known = {
            spec_id
            for spec_id in installer.miner_ids
        }
        for miner_id in tuple(state.scalar("MINER_IDS").split()):
            if miner_id not in known:
                continue
            prefix = _config_prefix(miner_id)
            state.environment[f"{prefix}_BIN"] = str(
                installer.get_miner_path(miner_id, require_installed=False)
            )
            state.environment[f"{prefix}_WORKDIR"] = str(
                installer.get_miner_workdir(miner_id)
            )
            state.environment.pop(f"{prefix}_LD_LIBRARY_PATH", None)

    @staticmethod
    def _apply_code_profile_specs(state: _EnvState) -> None:
        registered = tuple(
            miner
            for miner in state.scalar("MINER_IDS").split()
            if miner
        )
        for spec in PROFILE_SPECS.values():
            prefix = _config_prefix(spec.name)
            if not state.scalar(f"{prefix}_TARGET_HOST"):
                continue
            state.environment[f"{prefix}_DEFAULT_MINER"] = spec.default_miner
            state.environment[f"{prefix}_SUPPORTED_MINERS"] = " ".join(
                spec.supported_miners
            )
            state.environment.pop(f"{prefix}_WALLET", None)
            state.environment.pop(f"{prefix}_PASSWORD", None)
            for miner in registered:
                miner_prefix = _config_prefix(miner)
                state.environment.pop(
                    f"{prefix}_{miner_prefix}_TARGET_HOST",
                    None,
                )
                state.environment.pop(
                    f"{prefix}_{miner_prefix}_TARGET_PORT",
                    None,
                )
                state.arrays.pop(f"{prefix}_{miner_prefix}_ARGS", None)
            for miner, endpoint in spec.target_overrides.items():
                miner_prefix = _config_prefix(miner)
                state.environment[
                    f"{prefix}_{miner_prefix}_TARGET_HOST"
                ] = endpoint.host
                state.environment[
                    f"{prefix}_{miner_prefix}_TARGET_PORT"
                ] = str(endpoint.port)
            for miner, arguments in spec.miner_args.items():
                miner_prefix = _config_prefix(miner)
                state.arrays[f"{prefix}_{miner_prefix}_ARGS"] = arguments

    def _path_layout(self) -> PathLayout:
        base = PathLayout.from_environment(environ=self.environment)
        return PathLayout(
            scope=base.scope,
            config_dir=self.config_dir,
            data_dir=base.data_dir,
            cache_dir=base.cache_dir,
            state_dir=base.state_dir,
            log_dir=base.log_dir,
            runtime_dir=base.runtime_dir,
            miners_dir=base.miners_dir,
        )

    @staticmethod
    def _available_pools(state: _EnvState) -> list[str]:
        pools: list[str] = []
        for spec in PROFILE_SPECS.values():
            prefix = _config_prefix(spec.name)
            if (
                state.scalar(f"{prefix}_TARGET_HOST")
                and state.scalar(f"{prefix}_TARGET_PORT")
            ):
                pools.append(spec.name)
        return sorted(pools)

    def _build_miner_args(
        self,
        state: _EnvState,
        *,
        miner: str,
        pool: str,
        local_address: str,
        target_host: str,
        target_port: str,
        wallet: str,
        worker: str,
        password: str,
        extra_args: Sequence[str],
    ) -> tuple[str, ...]:
        key = f"{_config_prefix(pool)}_{_config_prefix(miner)}_ARGS"
        configured = state.array(key)
        if configured is None and key in state.environment:
            raise ProfileConfigError(
                f"{key} must be an indexed Bash argument array"
            )
        if configured is None:
            if not wallet:
                raise ProfileConfigError(f"Missing wallet for {miner}")
            arguments = self._legacy_miner_args(
                miner=miner,
                local_address=local_address,
                target_host=target_host,
                target_port=target_port,
                wallet=wallet,
                worker=worker,
                password=password,
            )
        else:
            if not configured:
                raise ProfileConfigError(
                    f"{key} must contain at least one argument"
                )
            replacements = {
                "{LOCAL_ADDRESS}": local_address,
                "{TARGET_HOST}": target_host,
                "{TARGET_PORT}": target_port,
                "{WALLET}": wallet,
                "{WORKER}": worker,
                "{PASSWORD}": password,
            }
            arguments = tuple(
                _replace_placeholders(argument, replacements)
                for argument in configured
            )
        arguments = (
            *arguments,
            *get_miner_gpu_arguments(
                miner=miner,
                config_file=self.config_file,
                command_runner=self._command_runner,
                environ=self.environment,
            )
        )
        return (*arguments, *extra_args)

    @staticmethod
    def _legacy_miner_args(
        *,
        miner: str,
        local_address: str,
        target_host: str,
        target_port: str,
        wallet: str,
        worker: str,
        password: str,
    ) -> tuple[str, ...]:
        stratum_pool = f"stratum+tcp://{local_address}"
        builders: dict[str, tuple[tuple[str, ...], ...]] = {
            "lpminer": (
                ("--algo", "pearl"),
                ("--pool", stratum_pool),
                ("--wallet", wallet),
                ("--worker", worker),
            ),
            "alpha-miner": (
                ("--pool", stratum_pool),
                ("--address", wallet),
                ("--worker", worker),
                ("--password", password),
            ),
            "wildrig": (
                ("--algo", "pearl"),
                ("--url", stratum_pool),
                ("--user", wallet),
                ("--pass", password),
                ("--worker", worker),
            ),
            "pearlfortune": (
                ("--proxy", local_address),
                ("--address", wallet),
                ("--worker", worker),
                ("-gpu",),
            ),
            "peakminer": (
                ("--url", local_address),
                ("--user", f"{wallet}.{worker}"),
            ),
            "srbminer": (
                ("--disable-cpu",),
                ("--algorithm", "pearlhash"),
                ("--pool", local_address),
                ("--wallet", f"{wallet}.{worker}"),
                ("--password", password),
            ),
            "krig-miner": (
                ("--url", f"stratum+ssl://{target_host}:{target_port}"),
                ("--user", f"{wallet}/{worker}"),
                ("--password", password),
            ),
        }
        try:
            groups = builders[miner]
        except KeyError as exc:
            raise ProfileConfigError(
                f"No argument builder is implemented for miner: {miner}"
            ) from exc
        return tuple(argument for group in groups for argument in group)

    @staticmethod
    def _local_address(local_listen: str) -> str:
        _, separator, local_address = local_listen.partition("://")
        if not separator or not local_address:
            raise ProfileConfigError(
                f"Invalid LOCAL_LISTEN in profiles config: {local_listen}"
            )
        return local_address

    def _manage_krig_redirect(
        self,
        *,
        miner: str,
        target_host: str,
        target_port: str,
    ) -> str | None:
        if not self.manage_krig_redirect:
            return None
        self._ensure_krig_redirect_script()
        if miner == "krig-miner":
            environment = self.environment.copy()
            environment.update(
                {
                    "KRIG_GOST_POOL_HOST": target_host,
                    "KRIG_GOST_POOL_PORT": target_port,
                    "KRIG_GOST_LOCAL_PORT": target_port,
                }
            )
            self._run_checked(
                (str(self.krig_redirect_script), "enable"),
                label="enable KRig redirect",
                environment=environment,
            )
            return "enable"

        self._run_checked(
            (str(self.krig_redirect_script), "disable"),
            label="disable KRig redirect",
        )
        return "disable"

    def _ensure_krig_redirect_script(self) -> None:
        if os.access(self.krig_redirect_script, os.X_OK):
            return
        if not os.access(self.krig_redirect_fallback, os.X_OK):
            raise ProfileConfigError(
                f"KRig redirect script is missing: "
                f"{self.krig_redirect_script}. Install its fallback copy."
            )
        try:
            self.krig_redirect_script.parent.mkdir(
                parents=True,
                mode=DEFAULT_CONFIG_DIRECTORY_MODE,
                exist_ok=True,
            )
            shutil.copyfile(
                self.krig_redirect_fallback,
                self.krig_redirect_script,
            )
            os.chmod(self.krig_redirect_script, 0o755)
        except OSError as exc:
            raise ProfileConfigError(
                f"Unable to restore KRig redirect script: {exc}"
            ) from exc

    def _service_exists(self, service: str) -> bool:
        result = self._run_command(
            (*self.systemctl_command, "cat", service)
        )
        return result.returncode == 0

    def _run_command(
        self,
        arguments: Sequence[str],
        *,
        environment: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        try:
            return self._command_runner(
                tuple(arguments),
                check=False,
                capture_output=True,
                text=True,
                timeout=DEFAULT_COMMAND_TIMEOUT_SECONDS,
                env=None if environment is None else dict(environment),
            )
        except FileNotFoundError as exc:
            raise ProfileCommandError(
                f"Command not found: {arguments[0]}"
            ) from exc
        except PermissionError as exc:
            raise ProfileCommandError(
                f"Permission denied while running: {arguments[0]}"
            ) from exc
        except subprocess.TimeoutExpired as exc:
            raise ProfileCommandError(
                f"Command timed out: {arguments[0]}"
            ) from exc
        except OSError as exc:
            raise ProfileCommandError(
                f"Unable to run {arguments[0]}: {exc}"
            ) from exc

    def _run_checked(
        self,
        arguments: Sequence[str],
        *,
        label: str,
        environment: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        result = self._run_command(arguments, environment=environment)
        if result.returncode != 0:
            detail = result.stderr.strip() or result.stdout.strip()
            suffix = f": {detail}" if detail else ""
            raise ProfileCommandError(
                f"Unable to {label}{suffix}"
            )
        return result


def _replace_placeholders(
    argument: str,
    replacements: Mapping[str, str],
) -> str:
    for placeholder, value in replacements.items():
        argument = argument.replace(placeholder, value)
    return argument


def switch_profile(
    pool: str,
    *,
    miner: str | None = None,
    miner_args: Sequence[str] = (),
    **kwargs: Any,
) -> ProfileSwitchResult:
    """Switch the active profile using the legacy environment layout."""

    return BaseApiSwitchProfile(**kwargs).switch(
        pool,
        miner=miner,
        miner_args=miner_args,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Switch the active Pearl pool/miner profile.",
    )
    parser.add_argument("--pool", required=True, help="remote pool name")
    parser.add_argument("--miner", help="compatible miner name")
    parser.add_argument(
        "--miner-arg",
        action="append",
        default=[],
        help="literal extra miner argument; may be repeated",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the profile switch as a command-line utility."""

    args = _build_parser().parse_args(argv)
    try:
        result = switch_profile(
            args.pool,
            miner=args.miner,
            miner_args=args.miner_arg,
        )
    except ProfileSwitchError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    print(f"Switched pool/miner: {result.pool}/{result.miner}")
    print(f"GOST target: {result.target_host}:{result.target_port}")
    print(f"Miner binary: {result.miner_bin}")
    print(f"Miner command: {shlex.join((result.miner_bin, *result.miner_args))}")
    for path in result.restored_config_files:
        print(f"Restored missing config: {path}")
    for key in result.restored_profile_values:
        print(f"Restored missing profile setting: {key}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
