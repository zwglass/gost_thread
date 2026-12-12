"""Tests for the Pearl miner start API."""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import tomli_w

from gost_thread.base_apis.baseapi_start_miners import (
    BaseApiStartMiners,
    MinerStartStatus,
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
    query_error: str | None = None,
) -> ServiceStatus:
    return ServiceStatus(
        name=name,
        load_state="loaded",
        active_state="active" if active else "inactive",
        sub_state="running" if active else "dead",
        unit_file_state="enabled" if enabled else "disabled",
        main_pid=123 if active else None,
        query_error=query_error,
    )


class BaseApiStartMinersTests(unittest.TestCase):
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
        self.command_environments: list[dict[str, str] | None] = []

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
        self.command_environments.append(None if env is None else dict(env))
        return subprocess.CompletedProcess(argv, 0, "", "")

    def status_provider_factory(
        self,
        *,
        client_active: bool = True,
        miner_active: bool = True,
        miner_enabled: bool = True,
        states: list[bool] | None = None,
    ) -> Any:
        client_states = iter(states or [])

        def provider(name: str) -> ServiceStatus:
            if name == GOST_CLIENT_SERVICE:
                try:
                    active = next(client_states)
                except StopIteration:
                    active = client_active
                return service_status(name, active=active)
            return service_status(
                name,
                active=miner_active,
                enabled=miner_enabled,
            )

        return provider

    def test_starts_installed_miner_after_client_is_ready(self) -> None:
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner()

        self.assertEqual(result.status, MinerStartStatus.STARTED)
        self.assertTrue(result.succeeded)
        self.assertFalse(result.client_restarted)
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "cat", GOST_CLIENT_SERVICE),
                ("systemctl", "cat", MINER_SERVICE),
                ("systemctl", "start", MINER_SERVICE),
            ],
        )
        self.assertEqual(self.command_timeouts, [60.0, 60.0, 60.0])

    def test_enables_disabled_miner_before_start(self) -> None:
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(
                miner_enabled=False,
            ),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner()

        self.assertTrue(result.succeeded)
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "cat", GOST_CLIENT_SERVICE),
                ("systemctl", "cat", MINER_SERVICE),
                ("systemctl", "enable", MINER_SERVICE),
                ("systemctl", "start", MINER_SERVICE),
            ],
        )

    def test_restarts_inactive_client_before_starting_miner(self) -> None:
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(
                states=[False, True],
            ),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner()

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
                ("systemctl", "start", MINER_SERVICE),
            ],
        )

    def test_profile_switch_preserves_literal_miner_arguments(self) -> None:
        argument = "space ; $(literal) 'quoted'"
        switcher = mock.Mock(return_value=mock.Mock(succeeded=True))
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            profile_switcher=switcher,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner(
            pool="luckypool",
            miner="srbminer",
            miner_args=(argument,),
        )

        self.assertTrue(result.succeeded)
        self.assertTrue(result.switched_profile)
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

    def test_builtin_profile_switch_uses_configured_runtime_file(self) -> None:
        source_config_dir = self.root / "source-config"
        runtime_file = self.root / "platform-config/runtime.toml"
        api = BaseApiStartMiners(
            use_sudo=False,
            config_dir=source_config_dir,
            runtime_file=runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        with mock.patch(
            "gost_thread.base_apis.baseapi_start_miners.BaseApiSwitchProfile"
        ) as switch_class:
            switch_class.return_value.switch.return_value = mock.Mock(
                succeeded=True
            )
            switched, error = api._switch_profile(
                "peryn",
                "onezerominer",
                (),
            )

        self.assertTrue(switched)
        self.assertIsNone(error)
        switch_class.assert_called_once_with(
            config_dir=source_config_dir,
            runtime_file=runtime_file,
            restart_services=False,
            systemctl_command=("systemctl",),
        )

    def test_enrolls_and_starts_api_before_preparing_miner(self) -> None:
        events: list[str] = []
        enrollment = mock.Mock(enrolled=True)
        api_runtime = mock.Mock()
        api_runtime.start_api.side_effect = lambda: events.append("api")

        def enroller() -> Any:
            events.append("enroll")
            return enrollment

        original_client_is_ready = BaseApiStartMiners.client_is_ready

        def client_is_ready(self: BaseApiStartMiners) -> tuple[bool, None]:
            events.append("client")
            return original_client_is_ready(self)

        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            node_enroller=enroller,
            api_runtime=api_runtime,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        with mock.patch.object(
            BaseApiStartMiners,
            "client_is_ready",
            client_is_ready,
        ):
            result = api.start_miner()

        self.assertTrue(result.succeeded)
        self.assertTrue(result.node_enrolled)
        self.assertTrue(result.api_started)
        self.assertEqual(events[:3], ["enroll", "api", "client"])
        api_runtime.start_api.assert_called_once_with()

    def test_api_start_failure_prevents_miner_start(self) -> None:
        api_runtime = mock.Mock()
        api_runtime.start_api.return_value = "health check failed"
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            api_runtime=api_runtime,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner()

        self.assertFalse(result.succeeded)
        self.assertIn("node API", result.error or "")
        self.assertNotIn(
            ("systemctl", "start", MINER_SERVICE),
            self.commands,
        )

    def test_unreachable_pool_prevents_miner_start(self) -> None:
        sleeps: list[float] = []
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: False,
            client_ready_attempts=2,
            client_ready_delay=0,
            sleep=sleeps.append,
        )

        result = api.start_miner()

        self.assertEqual(result.status, MinerStartStatus.FAILED)
        self.assertIn("not ready after 2 attempts", result.error)
        self.assertTrue(result.client_restarted)
        self.assertEqual(sleeps, [0, 0])
        self.assertNotIn(
            ("systemctl", "start", MINER_SERVICE),
            self.commands,
        )

    def test_profile_options_without_pool_are_rejected(self) -> None:
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner(miner="srbminer")

        self.assertEqual(result.status, MinerStartStatus.FAILED)
        self.assertIn("pool is required", result.error)
        self.assertEqual(self.commands, [])

    def test_started_command_with_non_running_service_is_failure(self) -> None:
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=self.runtime_file,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(miner_active=False),
            tcp_probe=lambda _host, _port: True,
        )

        result = api.start_miner()

        self.assertEqual(result.status, MinerStartStatus.FAILED)
        self.assertIn("did not start", result.message)

    def test_client_readiness_can_use_runtime_toml(self) -> None:
        runtime = self.root / "runtime.toml"
        runtime.write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "active_pool": "luckypool",
                    "active_miner": "srbminer",
                    "miner": {
                        "pool": "tcp://127.0.0.1:4444",
                        "args": [],
                    },
                }
            ),
            encoding="utf-8",
        )
        probes: list[tuple[str, int]] = []
        api = BaseApiStartMiners(
            use_sudo=False,
            runtime_file=runtime,
            command_runner=self.command_runner,
            status_provider=self.status_provider_factory(),
            tcp_probe=lambda host, port: probes.append((host, port)) or True,
        )

        result = api.start_miner()

        self.assertTrue(result.succeeded)
        self.assertIn(("127.0.0.1", 4444), probes)


if __name__ == "__main__":
    unittest.main()
