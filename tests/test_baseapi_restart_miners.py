"""Tests for the Pearl miner restart API."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import tomli_w

from gost_thread.base_apis.baseapi_restart_miners import (
    BaseApiRestartMiners,
    MinerRestartStatus,
)
from gost_thread.base_apis.baseapi_status import (
    GOST_CLIENT_SERVICE,
    MINER_SERVICE,
    ServiceStatus,
)


def service_status(
    name: str,
    *,
    active: bool = True,
    enabled: bool = True,
) -> ServiceStatus:
    return ServiceStatus(
        name=name,
        load_state="loaded",
        active_state="active" if active else "inactive",
        sub_state="running" if active else "dead",
        unit_file_state="enabled" if enabled else "disabled",
        main_pid=123 if active else None,
    )


class BaseApiRestartMinersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.runtime_file = self.root / "runtime.toml"
        self.runtime_file.write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "active_pool": "luckypool",
                    "active_miner": "srbminer",
                    "miner": {
                        "pool": "tcp://127.0.0.1:3333",
                        "args": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        self.commands: list[tuple[str, ...]] = []
        self.command_timeouts: list[float] = []

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def command_runner(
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
        if argv[-2:] == ("restart", MINER_SERVICE) and hasattr(
            self,
            "restart_returncode",
        ):
            return subprocess.CompletedProcess(
                argv,
                self.restart_returncode,
                "",
                "restart failed" if self.restart_returncode else "",
            )
        return subprocess.CompletedProcess(argv, 0, "", "")

    def status_provider_factory(
        self,
        *,
        client_states: list[bool] | None = None,
        miner_active: bool = True,
        miner_enabled: bool = True,
    ) -> Any:
        client_values = iter(client_states or [])

        def provider(name: str) -> ServiceStatus:
            if name == GOST_CLIENT_SERVICE:
                try:
                    active = next(client_values)
                except StopIteration:
                    active = True
                return service_status(name, active=active)
            return service_status(
                name,
                active=miner_active,
                enabled=miner_enabled,
            )

        return provider

    def api(
        self,
        *,
        profile_switcher: Any = None,
        client_states: list[bool] | None = None,
        miner_active: bool = True,
        miner_enabled: bool = True,
        tcp_ready: bool = True,
    ) -> BaseApiRestartMiners:
        return BaseApiRestartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            profile_switcher=profile_switcher,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(
                client_states=client_states,
                miner_active=miner_active,
                miner_enabled=miner_enabled,
            ),
            tcp_probe=lambda _host, _port: tcp_ready,
            sleep=lambda _seconds: None,
        )

    def test_restarts_miner_when_client_is_ready(self) -> None:
        result = self.api().restart_miner()

        self.assertEqual(result.status, MinerRestartStatus.RESTARTED)
        self.assertTrue(result.succeeded)
        self.assertFalse(result.client_restarted)
        self.assertTrue(result.miner_enabled)
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "cat", GOST_CLIENT_SERVICE),
                ("systemctl", "cat", MINER_SERVICE),
                ("systemctl", "restart", MINER_SERVICE),
            ],
        )
        self.assertNotIn(
            ("systemctl", "enable", MINER_SERVICE),
            self.commands,
        )
        self.assertEqual(self.command_timeouts, [60.0, 60.0, 60.0])

    def test_restarts_inactive_client_before_miner(self) -> None:
        result = self.api(client_states=[False, True]).restart_miner()

        self.assertTrue(result.succeeded)
        self.assertTrue(result.client_restarted)
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "cat", GOST_CLIENT_SERVICE),
                ("systemctl", "stop", GOST_CLIENT_SERVICE),
                ("systemctl", "start", GOST_CLIENT_SERVICE),
                ("systemctl", "cat", GOST_CLIENT_SERVICE),
                ("systemctl", "cat", MINER_SERVICE),
                ("systemctl", "restart", MINER_SERVICE),
            ],
        )

    def test_profile_switch_is_applied_before_restart(self) -> None:
        switcher = mock.Mock(return_value=mock.Mock(succeeded=True))
        argument = "space ; $(literal)"

        result = self.api(profile_switcher=switcher).restart_miner(
            pool="luckypool",
            miner="srbminer",
            miner_args=(argument,),
        )

        self.assertTrue(result.succeeded)
        self.assertTrue(result.switched_profile)
        self.assertTrue(result.client_restarted)
        switcher.assert_called_once_with(
            pool="luckypool",
            miner="srbminer",
            miner_args=(argument,),
        )
        self.assertEqual(
            self.commands[:2],
            [
                ("systemctl", "stop", GOST_CLIENT_SERVICE),
                ("systemctl", "start", GOST_CLIENT_SERVICE),
            ],
        )
        self.assertIn(
            ("systemctl", "restart", MINER_SERVICE),
            self.commands,
        )

    def test_command_failure_is_reported(self) -> None:
        self.restart_returncode = 1

        result = self.api().restart_miner()

        self.assertEqual(result.status, MinerRestartStatus.FAILED)
        self.assertIn("restart failed", result.error or "")

    def test_non_running_service_after_restart_is_failure(self) -> None:
        result = self.api(miner_active=False).restart_miner()

        self.assertEqual(result.status, MinerRestartStatus.FAILED)
        self.assertIn("did not restart", result.message)
        self.assertIn("inactive/dead", result.error or "")

    def test_missing_miner_unit_is_reported(self) -> None:
        def runner(
            arguments: Any,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            self.commands.append(argv)
            code = 1 if argv[-1:] == (MINER_SERVICE,) else 0
            return subprocess.CompletedProcess(argv, code, "", "")

        api = BaseApiRestartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
            sleep=lambda _seconds: None,
        )

        result = api.restart_miner()

        self.assertEqual(result.status, MinerRestartStatus.NOT_INSTALLED)
        self.assertFalse(result.succeeded)

    def test_profile_options_without_pool_are_rejected(self) -> None:
        result = self.api().restart_miner(miner="srbminer")

        self.assertEqual(result.status, MinerRestartStatus.FAILED)
        self.assertIn("pool is required", result.error or "")
        self.assertEqual(self.commands, [])


if __name__ == "__main__":
    unittest.main()
