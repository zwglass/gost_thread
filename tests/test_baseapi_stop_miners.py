"""Tests for the Pearl miner stop API."""

from __future__ import annotations

import json
import subprocess
import unittest
from typing import Any

from gost_thread.base_apis.baseapi_status import MINER_SERVICE, ServiceStatus
from gost_thread.base_apis.baseapi_stop_miners import (
    BaseApiStopMiners,
    MinerStopStatus,
)


def service_status(
    *,
    active: bool = False,
    enabled: bool = False,
) -> ServiceStatus:
    return ServiceStatus(
        name=MINER_SERVICE,
        load_state="loaded",
        active_state="active" if active else "inactive",
        sub_state="running" if active else "dead",
        unit_file_state="enabled" if enabled else "disabled",
        main_pid=123 if active else None,
    )


class BaseApiStopMinersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.commands: list[tuple[str, ...]] = []
        self.command_timeouts: list[float] = []

    def runner(
        self,
        arguments: Any,
        *,
        timeout: float,
        env: Any = None,
    ) -> subprocess.CompletedProcess[str]:
        self.assertGreater(timeout, 0)
        argv = tuple(arguments)
        self.commands.append(argv)
        self.command_timeouts.append(timeout)
        return subprocess.CompletedProcess(argv, 0, "", "")

    def test_stops_and_disables_installed_miner(self) -> None:
        api = BaseApiStopMiners(
            use_sudo=False,
            command_runner=self.runner,
            status_provider=lambda _name: service_status(),
        )

        result = api.stop_miner()

        self.assertEqual(result.status, MinerStopStatus.STOPPED)
        self.assertTrue(result.succeeded)
        self.assertFalse(result.miner_enabled)
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "cat", MINER_SERVICE),
                ("systemctl", "stop", MINER_SERVICE),
                ("systemctl", "disable", MINER_SERVICE),
            ],
        )
        self.assertEqual(self.command_timeouts, [60.0, 60.0, 60.0])
        json.dumps(result.to_dict())

    def test_missing_service_is_reported_without_commands(self) -> None:
        def missing_runner(
            arguments: Any,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout, env
            argv = tuple(arguments)
            self.commands.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "not found")

        api = BaseApiStopMiners(
            use_sudo=False,
            command_runner=missing_runner,
            status_provider=lambda _name: service_status(),
        )

        result = api.stop_miner()

        self.assertEqual(result.status, MinerStopStatus.NOT_INSTALLED)
        self.assertFalse(result.succeeded)
        self.assertEqual(
            self.commands,
            [("systemctl", "cat", MINER_SERVICE)],
        )

    def test_running_service_after_stop_is_failure(self) -> None:
        api = BaseApiStopMiners(
            use_sudo=False,
            command_runner=self.runner,
            status_provider=lambda _name: service_status(active=True),
        )

        result = api.stop_miner()

        self.assertEqual(result.status, MinerStopStatus.FAILED)
        self.assertIn("did not stop", result.message)

    def test_disable_error_is_preserved_in_result(self) -> None:
        def runner(
            arguments: Any,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout, env
            argv = tuple(arguments)
            self.commands.append(argv)
            if "disable" in argv:
                return subprocess.CompletedProcess(
                    argv,
                    1,
                    "",
                    "disable failed",
                )
            return subprocess.CompletedProcess(argv, 0, "", "")

        api = BaseApiStopMiners(
            use_sudo=False,
            command_runner=runner,
            status_provider=lambda _name: service_status(),
        )

        result = api.stop_miner()

        self.assertEqual(result.status, MinerStopStatus.FAILED)
        self.assertIn("disable failed", result.error)


if __name__ == "__main__":
    unittest.main()
