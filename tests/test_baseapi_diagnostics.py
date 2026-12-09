"""Tests for structured nvidia-smi and miner journal diagnostics."""

from __future__ import annotations

import json
import subprocess
import unittest
from typing import Any

from gost_thread.base_apis.baseapi_diagnostics import (
    BaseApiDiagnostics,
    get_miner_journal_result,
    get_nvidia_smi_result,
)
from gost_thread.base_utils.journalctl_log import JournalctlLog
from gost_thread.base_utils.nvidia_gpu_status import NvidiaGPUStatus


class BaseApiDiagnosticsTests(unittest.TestCase):
    def test_nvidia_smi_returns_default_command_output(self) -> None:
        calls: list[tuple[tuple[str, ...], float, Any]] = []

        def runner(
            arguments: object,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            calls.append((argv, timeout, env))
            return subprocess.CompletedProcess(
                argv,
                0,
                "GPU 0: RTX 3090\n",
                "",
            )

        result = get_nvidia_smi_result(
            command_runner=runner,
            environ={},
        )

        self.assertTrue(result.succeeded)
        self.assertEqual(result.arguments, ("nvidia-smi",))
        self.assertEqual(result.output, "GPU 0: RTX 3090\n")
        self.assertEqual(calls, [(("nvidia-smi",), 10.0, None)])
        json.dumps(result.to_dict())

    def test_nvidia_smi_accepts_literal_query_arguments(self) -> None:
        calls: list[tuple[str, ...]] = []

        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "0, RTX 3090", "")

        result = get_nvidia_smi_result(
            "--query-gpu=index,name",
            "--format=csv,noheader",
            command_runner=runner,
        )

        self.assertTrue(result.succeeded)
        self.assertEqual(
            calls,
            [
                (
                    "nvidia-smi",
                    "--query-gpu=index,name",
                    "--format=csv,noheader",
                )
            ],
        )

    def test_miner_journal_uses_expected_command(self) -> None:
        calls: list[tuple[str, ...]] = []

        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "miner log\n", "")

        result = get_miner_journal_result(command_runner=runner)

        self.assertTrue(result.succeeded)
        self.assertEqual(
            result.arguments,
            (
                "journalctl",
                "-u",
                "pearl-miner",
                "-n",
                "100",
                "--no-pager",
            ),
        )
        self.assertEqual(calls, [result.arguments])
        self.assertEqual(result.stdout, "miner log\n")

    def test_command_environment_overrides_are_supported(self) -> None:
        calls: list[tuple[str, ...]] = []

        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            calls.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        BaseApiDiagnostics(
            command_runner=runner,
            environ={
                "GOST_THREAD_NVIDIA_SMI": "/opt/bin/nvidia-smi --id=0",
                "GOST_THREAD_JOURNALCTL": "/opt/bin/journalctl",
            },
        ).nvidia_smi()
        get_miner_journal_result(
            command_runner=runner,
            environ={"GOST_THREAD_JOURNALCTL": "/opt/bin/journalctl"},
        )

        self.assertEqual(calls[0], ("/opt/bin/nvidia-smi", "--id=0"))
        self.assertEqual(calls[1][0], "/opt/bin/journalctl")

    def test_missing_command_is_returned_as_structured_failure(self) -> None:
        def runner(*_args: object, **_kwargs: object) -> Any:
            raise FileNotFoundError

        result = get_nvidia_smi_result(command_runner=runner)

        self.assertFalse(result.succeeded)
        self.assertEqual(result.returncode, 127)
        self.assertIn("command not found", result.stderr)

    def test_timeout_is_returned_as_structured_failure(self) -> None:
        def runner(
            arguments: object,
            *,
            timeout: float,
            env: Any = None,
        ) -> Any:
            raise subprocess.TimeoutExpired(tuple(arguments), timeout)  # type: ignore[arg-type]

        result = get_miner_journal_result(command_runner=runner)

        self.assertFalse(result.succeeded)
        self.assertTrue(result.timed_out)
        self.assertEqual(result.returncode, 124)

    def test_invalid_arguments_raise_value_error(self) -> None:
        with self.assertRaises(ValueError):
            get_miner_journal_result(lines=0)
        with self.assertRaises(ValueError):
            get_miner_journal_result(lines=10_001)
        with self.assertRaises(ValueError):
            get_miner_journal_result(unit="pearl-miner --all")
        with self.assertRaises(ValueError):
            get_nvidia_smi_result("")
        with self.assertRaises(ValueError):
            get_nvidia_smi_result(timeout=0)

    def test_gpu_utility_returns_parsed_status_data(self) -> None:
        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            if argv[1].startswith("--query-compute-apps"):
                output = "GPU-123, 456, python, 1024\n"
            else:
                output = (
                    "0, RTX 4090, 98, 75, 24564, 18432, 6132, "
                    "65, 420.5, 450, 70\n"
                )
            return subprocess.CompletedProcess(argv, 0, output, "")

        result = NvidiaGPUStatus(command_runner=runner).get_info()

        self.assertEqual(result.gpus[0].name, "RTX 4090")
        self.assertEqual(result.gpus[0].memory_used, 18432)
        self.assertEqual(result.processes[0].pid, 456)

    def test_gpu_utility_returns_names_without_full_status_query(self) -> None:
        calls: list[tuple[str, ...]] = []

        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            calls.append(argv)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\nNVIDIA GeForce RTX 4090\n",
                "",
            )

        names = NvidiaGPUStatus(command_runner=runner).get_gpu_names()

        self.assertEqual(
            names,
            ("NVIDIA GeForce RTX 3090", "NVIDIA GeForce RTX 4090"),
        )
        self.assertEqual(
            calls,
            [("nvidia-smi", "--query-gpu=name", "--format=csv,noheader")],
        )

    def test_journal_utility_returns_structured_lines(self) -> None:
        def runner(
            arguments: object,
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            return subprocess.CompletedProcess(
                argv,
                0,
                "first line\nsecond line\n",
                "",
            )

        result = JournalctlLog(command_runner=runner).get_info(
            unit="pearl-miner.service",
            lines=2,
        )

        self.assertEqual(result.unit, "pearl-miner.service")
        self.assertEqual(result.requested_lines, 2)
        self.assertEqual(result.lines, ["first line", "second line"])
        self.assertEqual(result.output, "first line\nsecond line\n")


if __name__ == "__main__":
    unittest.main()
