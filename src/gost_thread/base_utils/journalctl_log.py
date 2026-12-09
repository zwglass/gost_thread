"""Query journalctl output and expose it as structured data."""

from __future__ import annotations

import os
import re
from collections.abc import Mapping, Sequence
from typing import Final

from pydantic import BaseModel, Field

from .nvidia_gpu_status import (
    CommandRunner,
    TypeDiagnosticCommandResult,
    resolve_diagnostic_command,
    run_diagnostic_command,
    validate_diagnostic_timeout,
)

DEFAULT_JOURNALCTL: Final = "journalctl"
DEFAULT_MINER_JOURNAL_UNIT: Final = "pearl-miner"
DEFAULT_MINER_JOURNAL_LINES: Final = 100
DEFAULT_JOURNAL_TIMEOUT_SECONDS: Final = 10.0
MAX_JOURNAL_LINES: Final = 10_000

_UNIT_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.@:-]*$")


class TypeJournalctlLogResponse(BaseModel):
    """journalctl 查询结果。"""

    unit: str = Field(description="systemd unit 名称")
    requested_lines: int = Field(description="请求读取的日志行数")
    output: str = Field(description="journalctl 原始标准输出")
    lines: list[str] = Field(default_factory=list, description="按行拆分后的日志")


class JournalctlLog:
    """执行 journalctl 并返回日志数据。"""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.environment = dict(os.environ if environ is None else environ)
        self._command_runner = command_runner

    def get_command_result(
        self,
        *,
        unit: str = DEFAULT_MINER_JOURNAL_UNIT,
        lines: int = DEFAULT_MINER_JOURNAL_LINES,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_JOURNAL_TIMEOUT_SECONDS,
    ) -> TypeDiagnosticCommandResult:
        """执行 journalctl，返回原始标准输出和错误。"""

        selected_unit = validate_journal_unit(unit)
        selected_lines = validate_journal_lines(lines)
        selected_timeout = validate_diagnostic_timeout(timeout)
        selected = resolve_diagnostic_command(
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
        return run_diagnostic_command(
            "miner-journal",
            arguments,
            timeout=selected_timeout,
            command_runner=self._command_runner,
        )

    def get_info(
        self,
        *,
        unit: str = DEFAULT_MINER_JOURNAL_UNIT,
        lines: int = DEFAULT_MINER_JOURNAL_LINES,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_JOURNAL_TIMEOUT_SECONDS,
    ) -> TypeJournalctlLogResponse:
        """执行 journalctl，并把标准输出拆分为日志行。"""

        result = self.get_command_result(
            unit=unit,
            lines=lines,
            command=command,
            timeout=timeout,
        )
        if not result.succeeded:
            raise RuntimeError(f"journalctl 执行失败: {result.stderr}")

        return TypeJournalctlLogResponse(
            unit=unit.strip(),
            requested_lines=lines,
            output=result.stdout,
            lines=result.stdout.splitlines(),
        )


def validate_journal_unit(unit: str) -> str:
    """校验 systemd unit 名称，避免把额外参数拼进命令。"""

    if not isinstance(unit, str):
        raise TypeError(f"invalid systemd unit name: {unit!r}")
    selected = unit.strip()
    if _UNIT_RE.fullmatch(selected) is None:
        raise ValueError(f"invalid systemd unit name: {unit!r}")
    return selected


def validate_journal_lines(lines: int) -> int:
    if (
        isinstance(lines, bool)
        or not isinstance(lines, int)
        or not 1 <= lines <= MAX_JOURNAL_LINES
    ):
        raise ValueError(
            f"lines must be an integer from 1 to {MAX_JOURNAL_LINES}"
        )
    return lines


def get_journalctl_result(
    *,
    unit: str = DEFAULT_MINER_JOURNAL_UNIT,
    lines: int = DEFAULT_MINER_JOURNAL_LINES,
    command: str | Sequence[str] | None = None,
    timeout: float = DEFAULT_JOURNAL_TIMEOUT_SECONDS,
    command_runner: CommandRunner | None = None,
    environ: Mapping[str, str] | None = None,
) -> TypeDiagnosticCommandResult:
    """执行一次 journalctl 并返回结构化结果。"""

    return JournalctlLog(
        command_runner=command_runner,
        environ=environ,
    ).get_command_result(
        unit=unit,
        lines=lines,
        command=command,
        timeout=timeout,
    )
