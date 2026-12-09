"""Structured diagnostic output backed by the GPU and journal utilities.

This module keeps the existing diagnostics API stable while delegating command
execution and response data to ``nvidia_gpu_status`` and ``journalctl_log``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Final

from gost_thread.base_utils.journalctl_log import (
    DEFAULT_JOURNALCTL,
    DEFAULT_MINER_JOURNAL_LINES,
    DEFAULT_MINER_JOURNAL_UNIT,
    MAX_JOURNAL_LINES,
    JournalctlLog,
    get_journalctl_result,
)
from gost_thread.base_utils.nvidia_gpu_status import (
    DEFAULT_DIAGNOSTIC_TIMEOUT_SECONDS,
    DEFAULT_NVIDIA_SMI,
    CommandRunner,
    NvidiaGPUStatus,
    TypeDiagnosticCommandResult,
    get_nvidia_smi_result,
)

DEFAULT_TIMEOUT_SECONDS: Final = DEFAULT_DIAGNOSTIC_TIMEOUT_SECONDS

# Preserve the public diagnostics result type used by HTTP callers and tests.
DiagnosticCommandResult = TypeDiagnosticCommandResult


class BaseApiDiagnostics:
    """Diagnostic API facade over the GPU and journal utilities."""

    def __init__(
        self,
        *,
        command_runner: CommandRunner | None = None,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self._nvidia_gpu_status = NvidiaGPUStatus(
            command_runner=command_runner,
            environ=environ,
        )
        self._journalctl_log = JournalctlLog(
            command_runner=command_runner,
            environ=environ,
        )

    def nvidia_smi(
        self,
        *arguments: str,
        command: str | Sequence[str] | None = None,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
    ) -> DiagnosticCommandResult:
        """Run ``nvidia-smi`` through the NVIDIA utility."""

        return self._nvidia_gpu_status.get_command_result(
            *arguments,
            command=command,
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
        """Return recent miner journal data through the journal utility."""

        return self._journalctl_log.get_command_result(
            unit=unit,
            lines=lines,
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

    return get_journalctl_result(
        unit=unit,
        lines=lines,
        command=command,
        timeout=timeout,
        command_runner=command_runner,
        environ=environ,
    )


get_nvidia_smi = get_nvidia_smi_result
get_pearl_miner_journal = get_miner_journal_result

__all__ = [
    "DEFAULT_JOURNALCTL",
    "DEFAULT_MINER_JOURNAL_LINES",
    "DEFAULT_MINER_JOURNAL_UNIT",
    "DEFAULT_NVIDIA_SMI",
    "DEFAULT_TIMEOUT_SECONDS",
    "MAX_JOURNAL_LINES",
    "BaseApiDiagnostics",
    "DiagnosticCommandResult",
    "get_miner_journal_result",
    "get_nvidia_smi",
    "get_nvidia_smi_result",
    "get_pearl_miner_journal",
]
