"""Structured diagnostic command output for GPUs and miner logs.

The API executes commands as literal argv lists and returns their captured
result instead of printing. Expected execution failures such as a missing
command, permission denial, or timeout are represented by the return code and
error text, making the result safe to expose through a local CLI or HTTP API.
"""

from __future__ import annotations

import os
import re
import shlex
import subprocess
from math import isfinite
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

DEFAULT_NVIDIA_SMI: Final = "nvidia-smi"
DEFAULT_JOURNALCTL: Final = "journalctl"
DEFAULT_MINER_JOURNAL_UNIT: Final = "pearl-miner"
DEFAULT_MINER_JOURNAL_LINES: Final = 100
DEFAULT_TIMEOUT_SECONDS: Final = 10.0
MAX_JOURNAL_LINES: Final = 10_000

_UNIT_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*$")


class CommandRunner(Protocol):
    """Callable used to execute one diagnostic command without a shell."""

    def __call__(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        env: Mapping[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        """Execute ``arguments`` and return a completed process."""


@dataclass(frozen=True, slots=True)
class DiagnosticCommandResult:
    """JSON-serializable result of one diagnostic command."""

    name: str
    arguments: tuple[str, ...]
    returncode: int
    stdout: str = ""
    stderr: str = ""
    timed_out: bool = False

    @property
    def succeeded(self) -> bool:
        return self.returncode == 0

    @property
    def output(self) -> str:
        """Return command stdout for callers that only need the payload."""

        return self.stdout

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "command": list(self.arguments),
            "returncode": self.returncode,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "output": self.stdout,
            "timed_out": self.timed_out,
            "succeeded": self.succeeded,
        }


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


def _command_parts(
    command: str | Sequence[str] | None,
    *,
    environment: Mapping[str, str],
    environment_name: str,
    default: str,
) -> tuple[str, ...]:
    configured: str | Sequence[str]
    if command is None:
        configured = environment.get(environment_name, default)
    else:
        configured = command

    if isinstance(configured, str):
        parts = tuple(shlex.split(configured))
    else:
        parts = tuple(str(part) for part in configured)
    if not parts or not all(part for part in parts):
        raise ValueError("diagnostic command must not be empty")
    return parts


class BaseApiDiagnostics:
    """Run diagnostic commands with injectable execution and environment."""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.environment = dict(os.environ if environ is None else environ)
        self._command_runner = command_runner or _default_command_runner

    def nvidia_smi(
        self,
        *arguments: str,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> DiagnosticCommandResult:
        """Run ``nvidia-smi``, optionally followed by literal arguments."""

        timeout = _validate_timeout(timeout)
        selected = _command_parts(
            command,
            environment=self.environment,
            environment_name="GOST_THREAD_NVIDIA_SMI",
            default=DEFAULT_NVIDIA_SMI,
        )
        extra = _validate_arguments(arguments)
        return self._run(
            "nvidia-smi",
            (*selected, *extra),
            timeout=timeout,
        )

    def miner_journal(
        self,
        *,
        unit: str = DEFAULT_MINER_JOURNAL_UNIT,
        lines: int = DEFAULT_MINER_JOURNAL_LINES,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> DiagnosticCommandResult:
        """Return recent Pearl miner journal output."""

        selected_unit = _validate_unit(unit)
        selected_lines = _validate_lines(lines)
        timeout = _validate_timeout(timeout)
        selected = _command_parts(
            command,
            environment=self.environment,
            environment_name="GOST_THREAD_JOURNALCTL",
            default=DEFAULT_JOURNALCTL,
        )
        arguments = (
            *selected,
            "-u",
            selected_unit,
            "-n",
            str(selected_lines),
            "--no-pager",
        )
        return self._run("miner-journal", arguments, timeout=timeout)

    def _run(
        self,
        name: str,
        arguments: Sequence[str],
        *,
        timeout: float,
    ) -> DiagnosticCommandResult:
        argv = tuple(arguments)
        try:
            completed = self._command_runner(
                argv,
                timeout=timeout,
                env=None,
            )
        except FileNotFoundError:
            return DiagnosticCommandResult(
                name=name,
                arguments=argv,
                returncode=127,
                stderr=f"command not found: {argv[0]}",
            )
        except PermissionError:
            return DiagnosticCommandResult(
                name=name,
                arguments=argv,
                returncode=126,
                stderr=f"permission denied while running: {argv[0]}",
            )
        except subprocess.TimeoutExpired:
            return DiagnosticCommandResult(
                name=name,
                arguments=argv,
                returncode=124,
                stderr=f"command timed out after {timeout:g} seconds",
                timed_out=True,
            )
        except OSError as exc:
            return DiagnosticCommandResult(
                name=name,
                arguments=argv,
                returncode=125,
                stderr=f"unable to run {argv[0]}: {exc}",
            )

        return DiagnosticCommandResult(
            name=name,
            arguments=argv,
            returncode=completed.returncode,
            stdout=completed.stdout or "",
            stderr=completed.stderr or "",
        )


def _validate_timeout(timeout: float) -> float:
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not isfinite(timeout)
        or timeout <= 0
    ):
        raise ValueError("timeout must be greater than zero")
    return float(timeout)


def _validate_arguments(arguments: Sequence[str]) -> tuple[str, ...]:
    selected = tuple(arguments)
    if not all(isinstance(argument, str) and argument for argument in selected):
        raise ValueError("diagnostic arguments must be non-empty strings")
    return selected


def _validate_unit(unit: str) -> str:
    if not isinstance(unit, str):
        raise ValueError(f"invalid systemd unit name: {unit!r}")
    selected = unit.strip()
    if _UNIT_RE.fullmatch(selected) is None:
        raise ValueError(f"invalid systemd unit name: {unit!r}")
    return selected


def _validate_lines(lines: int) -> int:
    if (
        isinstance(lines, bool)
        or not isinstance(lines, int)
        or not 1 <= lines <= MAX_JOURNAL_LINES
    ):
        raise ValueError(
            f"lines must be an integer from 1 to {MAX_JOURNAL_LINES}"
        )
    return lines


def get_nvidia_smi_result(
    *arguments: str,
    command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> DiagnosticCommandResult:
    """Run ``nvidia-smi`` once and return its captured output."""

    return BaseApiDiagnostics(
        command_runner=command_runner,
        environ=environ,
    ).nvidia_smi(
        *arguments,
        command=command,
        timeout=timeout,
    )


def get_miner_journal_result(
    *,
    unit: str = DEFAULT_MINER_JOURNAL_UNIT,
    lines: int = DEFAULT_MINER_JOURNAL_LINES,
    command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> DiagnosticCommandResult:
    """Run the miner journal query and return its captured output."""

    return BaseApiDiagnostics(
        command_runner=command_runner,
        environ=environ,
    ).miner_journal(
        unit=unit,
        lines=lines,
        command=command,
        timeout=timeout,
    )


get_nvidia_smi = get_nvidia_smi_result
get_pearl_miner_journal = get_miner_journal_result
