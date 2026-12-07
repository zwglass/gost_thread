"""Tests for the structured systemd mining status API."""

from __future__ import annotations

import json
import subprocess
import unittest
from unittest import mock

from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    MINER_SERVICE,
    BaseApiStatus,
    get_mining_status,
    query_service_status,
)


def service_output(
    name: str,
    *,
    load_state: str = "loaded",
    active_state: str = "active",
    sub_state: str = "running",
    main_pid: int = 123,
) -> str:
    return "\n".join(
        (
            f"Id={name}",
            f"Description={name} description",
            f"LoadState={load_state}",
            f"ActiveState={active_state}",
            f"SubState={sub_state}",
            "UnitFileState=enabled",
            f"MainPID={main_pid}",
            "ExecMainStatus=0",
            "Result=success",
            "ActiveEnterTimestamp=Sun 2026-12-07 10:00:00 CST",
            "InactiveEnterTimestamp=",
        )
    )


class BaseApiStatusTests(unittest.TestCase):
    def test_get_mining_status_reports_running_data_path(self) -> None:
        outputs = {
            name: service_output(name)
            for name in DEFAULT_SERVICE_NAMES
        }

        def fake_run(
            arguments: list[str],
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            service_name = arguments[2]
            return subprocess.CompletedProcess(
                arguments,
                returncode=0,
                stdout=outputs[service_name],
                stderr="",
            )

        with mock.patch(
            "gost_thread.base_apis.baseapi_status.subprocess.run",
            side_effect=fake_run,
        ) as run:
            status = get_mining_status(systemctl_command="/bin/systemctl")

        self.assertTrue(status.mining_running)
        self.assertTrue(status.miner_running)
        self.assertTrue(status.gost_client_running)
        self.assertTrue(status.gost_server_running)
        self.assertTrue(status.all_services_running)
        self.assertEqual(status.miner.main_pid, 123)
        self.assertEqual(run.call_count, len(DEFAULT_SERVICE_NAMES))
        self.assertNotIn("shell", run.call_args.kwargs)

    def test_stopped_miner_means_mining_is_not_running(self) -> None:
        outputs = {
            name: service_output(name)
            for name in DEFAULT_SERVICE_NAMES
        }
        outputs[MINER_SERVICE] = service_output(
            MINER_SERVICE,
            active_state="inactive",
            sub_state="dead",
            main_pid=0,
        )

        def fake_run(
            arguments: list[str],
            **_kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            return subprocess.CompletedProcess(
                arguments,
                returncode=0,
                stdout=outputs[arguments[2]],
                stderr="",
            )

        with mock.patch(
            "gost_thread.base_apis.baseapi_status.subprocess.run",
            side_effect=fake_run,
        ):
            status = get_mining_status()

        self.assertFalse(status.mining_running)
        self.assertFalse(status.miner_running)
        self.assertTrue(status.gost_client_running)
        self.assertFalse(status.all_services_running)
        self.assertIsNone(status.miner.main_pid)

    def test_missing_service_is_reported_without_raising(self) -> None:
        output = "\n".join(
            (
                "Id=pearl-miner.service",
                "LoadState=not-found",
                "ActiveState=inactive",
                "SubState=dead",
                "MainPID=0",
            )
        )
        completed = subprocess.CompletedProcess(
            ["systemctl"],
            returncode=1,
            stdout=output,
            stderr="Unit not found",
        )

        with mock.patch(
            "gost_thread.base_apis.baseapi_status.subprocess.run",
            return_value=completed,
        ):
            service = query_service_status(MINER_SERVICE)

        self.assertEqual(service.load_state, "not-found")
        self.assertEqual(service.active_state, "inactive")
        self.assertFalse(service.is_running)
        self.assertIsNone(service.query_error)

    def test_unavailable_systemctl_is_returned_as_query_error(self) -> None:
        with mock.patch(
            "gost_thread.base_apis.baseapi_status.subprocess.run",
            side_effect=FileNotFoundError,
        ):
            service = query_service_status(
                MINER_SERVICE,
                systemctl_command="/missing/systemctl",
            )

        self.assertEqual(service.active_state, "unknown")
        self.assertIn("not found", service.query_error)

    def test_object_adapter_and_dict_output_are_json_serializable(self) -> None:
        completed = subprocess.CompletedProcess(
            ["systemctl"],
            returncode=0,
            stdout=service_output(MINER_SERVICE),
            stderr="",
        )
        adapter = BaseApiStatus(service_names=(MINER_SERVICE,))

        with mock.patch(
            "gost_thread.base_apis.baseapi_status.subprocess.run",
            return_value=completed,
        ):
            result = adapter.get_status_dict()

        self.assertTrue(result["miner_running"])
        json.dumps(result)

    def test_empty_service_list_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            get_mining_status(service_names=())


if __name__ == "__main__":
    unittest.main()
