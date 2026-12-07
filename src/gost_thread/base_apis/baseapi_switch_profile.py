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
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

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
        if candidate is not None and (candidate / "configs/profiles.env").is_file():
            return candidate
    return Path(__file__).resolve().parents[3]


def _validate_identifier(label: str, value: str) -> str:
    if not value or _IDENTIFIER_RE.fullmatch(value) is None:
        raise ProfileConfigError(f"Invalid {label} name: {value}")
    return value


def _contains_word(words: str, wanted: str) -> bool:
    return wanted in words.split()


def _quote_env_value(value: str) -> str:
    return "'" + value.replace("'", "'\\''") + "'"


def _render_env(assignments: Sequence[tuple[str, str]]) -> str:
    return "".join(f"{key}={_quote_env_value(value)}\n" for key, value in assignments)


def _write_atomic(path: Path, content: str) -> None:
    path.parent.mkdir(
        parents=True,
        mode=DEFAULT_CONFIG_DIRECTORY_MODE,
        exist_ok=True,
    )
    temporary_path: Path | None = None
    try:
        descriptor, temporary_name = tempfile.mkstemp(
            dir=path.parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
        )
        temporary_path = Path(temporary_name)
        with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.fchmod(temporary.fileno(), DEFAULT_CONFIG_FILE_MODE)
        os.replace(temporary_path, path)
        _fsync_directory(path.parent)
    except OSError as exc:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
        raise ProfileConfigError(f"Unable to write {path}: {exc}") from exc


def _write_runtime_atomically(
    files: Mapping[Path, str],
) -> None:
    """Atomically replace related runtime files and roll back on failure."""

    previous: dict[Path, bytes | None] = {}
    staged: dict[Path, Path] = {}
    replaced: list[Path] = []
    try:
        for path, content in files.items():
            path.parent.mkdir(
                parents=True,
                mode=DEFAULT_CONFIG_DIRECTORY_MODE,
                exist_ok=True,
            )
            try:
                previous[path] = path.read_bytes()
            except FileNotFoundError:
                previous[path] = None
            descriptor, temporary_name = tempfile.mkstemp(
                dir=path.parent,
                prefix=f".{path.name}.",
                suffix=".tmp",
            )
            staged[path] = Path(temporary_name)
            with os.fdopen(descriptor, "w", encoding="utf-8") as temporary:
                temporary.write(content)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.fchmod(temporary.fileno(), DEFAULT_CONFIG_FILE_MODE)

        for path, temporary_path in staged.items():
            os.replace(temporary_path, path)
            replaced.append(path)

        for path in files:
            _fsync_directory(path.parent)
    except OSError as exc:
        for path, temporary_path in staged.items():
            temporary_path.unlink(missing_ok=True)
        for path in reversed(replaced):
            original = previous[path]
            try:
                if original is None:
                    path.unlink(missing_ok=True)
                else:
                    _write_bytes_atomic(path, original)
            except OSError:
                pass
        raise ProfileConfigError(
            f"Unable to update runtime configs: {exc}"
        ) from exc


def _write_bytes_atomic(path: Path, content: bytes) -> None:
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent,
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as temporary:
            temporary.write(content)
            temporary.flush()
            os.fsync(temporary.fileno())
            os.fchmod(temporary.fileno(), DEFAULT_CONFIG_FILE_MODE)
        os.replace(temporary_path, path)
    except BaseException:
        temporary_path.unlink(missing_ok=True)
        raise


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


def _copy_template(source: Path, destination: Path) -> None:
    if not source.is_file():
        raise ProfileConfigError(
            f"Missing config and template: {destination}, {source}"
        )
    try:
        content = source.read_bytes()
    except OSError as exc:
        raise ProfileConfigError(
            f"Unable to read config template {source}: {exc}"
        ) from exc
    destination.parent.mkdir(
        parents=True,
        mode=DEFAULT_CONFIG_DIRECTORY_MODE,
        exist_ok=True,
    )
    _write_bytes_atomic(destination, content)


class BaseApiSwitchProfile:
    """Validate and activate one legacy pool/miner profile."""

    def __init__(
        self,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        profiles_file: str | os.PathLike[str] | None = None,
        miners_file: str | os.PathLike[str] | None = None,
        client_file: str | os.PathLike[str] | None = None,
        miner_file: str | os.PathLike[str] | None = None,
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
        self.template_dir = selected_project_dir / "configs"
        self.profiles_file = Path(
            profiles_file
            if profiles_file is not None
            else selected_config_dir / "profiles.env"
        )
        self.miners_file = Path(
            miners_file
            if miners_file is not None
            else selected_config_dir / "miners.env"
        )
        self.client_file = Path(
            client_file
            if client_file is not None
            else selected_config_dir / "client.env"
        )
        self.miner_file = Path(
            miner_file
            if miner_file is not None
            else selected_config_dir / "miner.env"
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
            profiles_file=self.profiles_file,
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

        restored_files = self._restore_missing_configs()
        if not self.client_file.is_file():
            raise ProfileConfigError(
                f"Missing client config: {self.client_file}. "
                "It contains relay credentials and is not recreated."
            )

        state = _EnvState.from_environment(self.environment)
        state.load(self.profiles_file)
        state.load(self.miners_file)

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
                f"Missing {pool_prefix}_TARGET_PORT in {self.profiles_file}"
            )

        miner = miner or default_miner
        if not miner:
            raise ProfileConfigError(
                f"Missing {pool_prefix}_DEFAULT_MINER in {self.profiles_file}"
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
        miner_ld_library_path = state.scalar(
            f"{miner_prefix}_LD_LIBRARY_PATH"
        )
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
                f"Missing LOCAL_LISTEN in {self.profiles_file}"
            )
        if not worker:
            raise ProfileConfigError(
                f"Missing WORKER_NAME in {self.profiles_file}"
            )
        if not miner_bin:
            raise ProfileConfigError(
                f"Missing {miner_prefix}_BIN in {self.miners_file}"
            )
        if not miner_workdir:
            raise ProfileConfigError(
                f"Missing {miner_prefix}_WORKDIR in {self.miners_file}"
            )

        restored_profile_values: list[str] = []
        if miner == "krig-miner":
            restored_profile_values = self._restore_krig_settings(state)
            if restored_profile_values:
                state = _EnvState.from_environment(self.environment)
                state.load(self.profiles_file)
                state.load(self.miners_file)
                miner_target_host = state.scalar(
                    f"{pool_prefix}_{miner_prefix}_TARGET_HOST"
                )
                miner_target_port = state.scalar(
                    f"{pool_prefix}_{miner_prefix}_TARGET_PORT"
                )

        if miner_target_host or miner_target_port:
            if not miner_target_host:
                raise ProfileConfigError(
                    f"Missing {pool_prefix}_{miner_prefix}_TARGET_HOST "
                    f"in {self.profiles_file}"
                )
            if not miner_target_port:
                raise ProfileConfigError(
                    f"Missing {pool_prefix}_{miner_prefix}_TARGET_PORT "
                    f"in {self.profiles_file}"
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

        client_values = self._read_client_values()
        local_forward = f"{local_listen}/{target_host}:{target_port}"
        client_content = _render_env(
            (
                ("GOST_BIN", client_values["GOST_BIN"]),
                ("GOST_USER", client_values["GOST_USER"]),
                ("GOST_PASSWORD", client_values["GOST_PASSWORD"]),
                ("LOCAL_FORWARD", local_forward),
                ("REMOTE_RELAY", client_values["REMOTE_RELAY"]),
            )
        )
        miner_assignments: list[tuple[str, str]] = [
            ("ACTIVE_POOL", pool),
            ("ACTIVE_MINER", miner),
            ("MINER_BIN", miner_bin),
            ("MINER_WORKDIR", miner_workdir),
            ("MINER_POOL", local_listen),
            ("MINER_LD_LIBRARY_PATH", miner_ld_library_path),
            ("MINER_ARG_COUNT", str(len(built_args))),
        ]
        miner_assignments.extend(
            (f"MINER_ARG_{index}", argument)
            for index, argument in enumerate(built_args)
        )
        miner_content = _render_env(miner_assignments)
        _write_runtime_atomically(
            {
                self.client_file: client_content,
                self.miner_file: miner_content,
            }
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
            client_config_file=self.client_file,
            miner_config_file=self.miner_file,
            restored_profile_values=tuple(restored_profile_values),
            krig_redirect_action=krig_action,
            services_restarted=tuple(restarted),
            restored_config_files=tuple(restored_files),
        )

    def _read_profile_state(self) -> _EnvState:
        state = _EnvState.from_environment(self.environment)
        state.load(self.profiles_file)
        if self.miners_file.is_file():
            state.load(self.miners_file)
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

    def _restore_missing_configs(self) -> list[Path]:
        restored: list[Path] = []
        for destination, template_name in (
            (self.profiles_file, "profiles.env"),
            (self.miners_file, "miners.env"),
        ):
            if destination.is_file():
                continue
            _copy_template(self.template_dir / template_name, destination)
            restored.append(destination)
        return restored

    def _restore_krig_settings(self, state: _EnvState) -> list[str]:
        template_state = _EnvState.from_environment(self.environment)
        template_state.load(self.template_dir / "profiles.env")
        restored: list[str] = []
        additions: list[str] = []

        for key in (
            "KRYPTEX_KRIG_MINER_TARGET_HOST",
            "KRYPTEX_KRIG_MINER_TARGET_PORT",
        ):
            if state.scalar(key):
                continue
            value = template_state.scalar(key)
            if not value:
                raise ProfileConfigError(
                    f"Missing required profile setting and template value: {key}"
                )
            additions.append(f"{key}={value}\n")
            state.environment[key] = value
            restored.append(key)

        if additions:
            try:
                current = self.profiles_file.read_text(encoding="utf-8")
            except OSError as exc:
                raise ProfileConfigError(
                    f"Unable to read {self.profiles_file}: {exc}"
                ) from exc
            if current and not current.endswith("\n"):
                current += "\n"
            _write_atomic(self.profiles_file, current + "".join(additions))
        return restored

    @staticmethod
    def _available_pools(state: _EnvState) -> list[str]:
        registered_miners = tuple(
            miner
            for miner in state.scalar("MINER_IDS").split()
            if miner
        )
        pools: list[str] = []
        for key in state.environment:
            if not key.endswith("_TARGET_HOST"):
                continue
            if f"{key[:-len('_TARGET_HOST')]}_TARGET_PORT" not in state.environment:
                continue
            prefix = key[: -len("_TARGET_HOST")]
            overridden_miner = next(
                (
                    miner
                    for miner in registered_miners
                    if prefix.endswith(f"_{_config_prefix(miner)}")
                ),
                None,
            )
            if overridden_miner is not None:
                parent_prefix = prefix[
                    : -len(f"_{_config_prefix(overridden_miner)}")
                ]
                if (
                    parent_prefix
                    and f"{parent_prefix}_TARGET_HOST" in state.environment
                ):
                    continue
            pools.append(prefix.lower().replace("_", "-"))
        return sorted(set(pools))

    def _read_client_values(self) -> dict[str, str]:
        values = {
            key: self._read_client_value(key)
            for key in ("GOST_BIN", "GOST_USER", "GOST_PASSWORD", "REMOTE_RELAY")
        }
        if not values["GOST_BIN"]:
            raise ProfileConfigError(
                f"Missing GOST_BIN in {self.client_file}"
            )
        if not values["REMOTE_RELAY"]:
            raise ProfileConfigError(
                f"Missing REMOTE_RELAY in {self.client_file}"
            )
        return values

    def _read_client_value(self, key: str) -> str:
        try:
            content = self.client_file.read_text(encoding="utf-8")
        except OSError as exc:
            raise ProfileConfigError(
                f"Unable to read {self.client_file}: {exc}"
            ) from exc

        selected: str | None = None
        for line in content.splitlines():
            match = _ASSIGNMENT_RE.fullmatch(line)
            if match is not None and match.group(1) == key:
                selected = match.group(2)
        if selected is None:
            raise ProfileConfigError(
                f"Missing {key} in {self.client_file}"
            )

        # Match the legacy reader: these client settings never legitimately
        # contain shell quoting characters, and removing them repairs configs
        # polluted by repeated re-quoting.
        return (
            selected.replace("\\", "")
            .replace("'", "")
            .replace('"', "")
        )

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
            }
            arguments = tuple(
                _replace_placeholders(argument, replacements)
                for argument in configured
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
