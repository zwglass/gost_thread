"""Tests for generic GOST systemd service actions."""

from __future__ import annotations

import subprocess
import unittest

from gost_thread.base_apis.baseapi_manage_services import (
    BaseApiManageServices,
    ServiceAction,
)
from gost_thread.base_apis.baseapi_status import (
    GOST_CLIENT_SERVICE,
    ServiceStatus,
)


def service_status(*, active: bool) -> ServiceStatus:
    return ServiceStatus(
        name=GOST_CLIENT_SERVICE,
        load_state="loaded",
        active_state="active" if active else "inactive",
        sub_state="running" if active else "dead",
        unit_file_state="enabled",
        main_pid=123 if active else None,
    )


class BaseApiManageServicesTests(unittest.TestCase):
    def test_start_runs_systemctl_and_confirms_running_state(self) -> None:
        commands: list[tuple[str, ...]] = []
        timeouts: list[float] = []

        def runner(
            arguments: object,
            *,
            timeout: float,
            env: object = None,
        ) -> subprocess.CompletedProcess[str]:
            self.assertGreater(timeout, 0)
            argv = tuple(arguments)  # type: ignore[arg-type]
            commands.append(argv)
            timeouts.append(timeout)
            return subprocess.CompletedProcess(argv, 0, "", "")

        api = BaseApiManageServices(
            use_sudo=False,
            command_runner=runner,
            status_provider=lambda _name: service_status(active=True),
        )

        result = api.manage(GOST_CLIENT_SERVICE, ServiceAction.START)

        self.assertTrue(result.succeeded)
        self.assertEqual(result.message, f"Started {GOST_CLIENT_SERVICE}")
        self.assertEqual(
            commands,
            [("systemctl", "start", GOST_CLIENT_SERVICE)],
        )
        self.assertEqual(timeouts, [60.0])

    def test_stop_requires_command_success_and_inactive_state(self) -> None:
        commands: list[tuple[str, ...]] = []

        def runner(
            arguments: object,
            *,
            timeout: float,
            env: object = None,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)  # type: ignore[arg-type]
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 1, "", "stop failed")

        api = BaseApiManageServices(
            use_sudo=False,
            command_runner=runner,
            status_provider=lambda _name: service_status(active=False),
        )

        result = api.manage(GOST_CLIENT_SERVICE, "stop")

        self.assertFalse(result.succeeded)
        self.assertIn("stop failed", result.error or "")
        self.assertEqual(
            commands,
            [("systemctl", "stop", GOST_CLIENT_SERVICE)],
        )

    def test_restart_succeeds_only_when_service_is_running(self) -> None:
        api = BaseApiManageServices(
            use_sudo=False,
            command_runner=lambda arguments, **_kwargs: subprocess.CompletedProcess(
                arguments,
                0,
                "",
                "",
            ),
            status_provider=lambda _name: service_status(active=False),
        )

        result = api.manage(GOST_CLIENT_SERVICE, "restart")

        self.assertFalse(result.succeeded)
        self.assertIn("inactive/dead", result.error or "")


if __name__ == "__main__":
    unittest.main()
