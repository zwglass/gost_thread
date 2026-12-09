"""Tests for the local gost-thread CLI adapter."""

from __future__ import annotations

import io
import json
import shutil
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    MiningStatus,
    ServiceStatus,
)
from gost_thread.base_apis.baseapi_switch_profile import ProfileSwitchResult
from gost_thread.cli import main

PROJECT_ROOT = Path(__file__).resolve().parents[1]


def running_service(name: str) -> ServiceStatus:
    return ServiceStatus(
        name=name,
        load_state="loaded",
        active_state="active",
        sub_state="running",
        unit_file_state="enabled",
        main_pid=123,
    )


def run_cli(*arguments: str) -> tuple[int, str, str]:
    stdout = io.StringIO()
    stderr = io.StringIO()
    with redirect_stdout(stdout), redirect_stderr(stderr):
        result = main(arguments)
    return result, stdout.getvalue(), stderr.getvalue()


class CliTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.config_dir / "config.toml",
        )
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            self.config_dir / "miners.toml",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def common(self) -> tuple[str, ...]:
        return (
            "--config-dir",
            str(self.config_dir),
            "--project-dir",
            str(PROJECT_ROOT),
        )

    def test_global_json_lists_profiles(self) -> None:
        code, stdout, stderr = run_cli(
            "--json",
            "profiles",
            "list",
            *self.common(),
        )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertTrue(payload["ok"])
        names = {profile["name"] for profile in payload["data"]}
        self.assertIn("luckypool", names)
        self.assertNotIn("kryptex-krig-miner", names)

    def test_profiles_validate_returns_stable_exit_code(self) -> None:
        code, stdout, _stderr = run_cli(
            "profiles",
            "validate",
            "--json",
            *self.common(),
        )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["data"]["valid"])

    def test_status_json_uses_mining_health(self) -> None:
        status = MiningStatus(
            services=tuple(
                running_service(name) for name in DEFAULT_SERVICE_NAMES
            ),
            queried_at=datetime(2026, 12, 7, tzinfo=UTC),
        )

        with mock.patch(
            "gost_thread.cli.get_mining_status",
            return_value=status,
        ) as get_status:
            code, stdout, _stderr = run_cli("status", "--json")

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["data"]["mining_running"])
        get_status.assert_called_once_with(
            service_names=DEFAULT_SERVICE_NAMES,
            systemctl_command=None,
            timeout=5.0,
        )

    def test_miner_status_uses_explicit_miners_directory(self) -> None:
        miners_dir = self.root / "miners"

        code, stdout, _stderr = run_cli(
            "miners",
            "status",
            "srbminer",
            "--json",
            "--miners-dir",
            str(miners_dir),
        )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["data"]["miners_dir"],
            str(miners_dir.resolve()),
        )
        self.assertFalse(payload["data"]["miners"][0]["executable"])

    def test_profile_use_json_does_not_expose_miner_arguments(self) -> None:
        result = ProfileSwitchResult(
            pool="luckypool",
            miner="srbminer",
            target_host="pool.example",
            target_port="3333",
            local_forward="tcp://127.0.0.1:3333/pool.example:3333",
            miner_bin="/tmp/miner",
            miner_workdir="/tmp",
            miner_args=("--wallet", "secret-wallet", "--password", "secret"),
            client_config_file=self.config_dir / "config.toml",
            miner_config_file=self.config_dir / "runtime.toml",
        )

        with mock.patch(
            "gost_thread.cli.BaseApiSwitchProfile.switch",
            return_value=result,
        ):
            code, stdout, _stderr = run_cli(
                "profiles",
                "use",
                "luckypool",
                "--miner",
                "srbminer",
                "--json",
                *self.common(),
            )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(payload["data"]["miner_args_count"], 4)
        self.assertNotIn("secret-wallet", stdout)
        self.assertNotIn("miner_args", payload["data"])

    def test_unknown_profile_returns_json_error(self) -> None:
        code, stdout, _stderr = run_cli(
            "profiles",
            "show",
            "missing",
            "--json",
            *self.common(),
        )

        payload = json.loads(stdout)
        self.assertEqual(code, 1)
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["type"], "UnknownProfileError")

    def test_services_start_all_manages_both_gost_units(self) -> None:
        result = mock.Mock()
        result.succeeded = True
        result.message = "Started"
        result.error = None
        result.to_dict.return_value = {"succeeded": True}

        with mock.patch(
            "gost_thread.cli.manage_service",
            side_effect=[result, result],
        ) as manage:
            code, _stdout, _stderr = run_cli(
                "services",
                "start",
                "all",
                "--no-sudo",
            )

        self.assertEqual(code, 0)
        self.assertEqual(manage.call_count, 2)
        self.assertEqual(
            [call.args[0] for call in manage.call_args_list],
            ["gost-server.service", "gost-client.service"],
        )

    def test_config_validate_and_redacted_show(self) -> None:
        code, stdout, _stderr = run_cli(
            "config",
            "validate",
            "--config-dir",
            str(self.config_dir),
            "--json",
        )
        validated = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(validated["data"]["valid"])

        code, stdout, _stderr = run_cli(
            "config",
            "show",
            "--config-dir",
            str(self.config_dir),
            "--json",
        )
        shown = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(shown["data"]["gost"]["client"]["password"], "***")
        self.assertNotIn("CHANGE_ME_PASSWORD", stdout)
        self.assertNotIn("prl1p22", stdout)

    def test_gateway_enroll_writes_private_node_credentials(self) -> None:
        credentials = self.root / "node-auth.env"
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "ok": True,
            "data": {
                "node_id": "node-123",
                "node_signing_key": "node-signing-secret",
            },
        }

        with mock.patch("httpx.post", return_value=response) as post:
            code, stdout, stderr = run_cli(
                "gateway",
                "enroll",
                "--gateway",
                "https://10.0.0.20:8766",
                "--code",
                "one-time-code",
                "--name",
                "worker-a",
                "--endpoint",
                "http://10.0.0.21:8765",
                "--credentials-file",
                str(credentials),
                "--json",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertNotIn("node-signing-secret", stdout)
        self.assertIn("node-123", stdout)
        content = credentials.read_text(encoding="utf-8")
        self.assertIn("GOST_THREAD_ROLE=node", content)
        self.assertIn(
            "GOST_THREAD_GATEWAY_URL=https://10.0.0.20:8766",
            content,
        )
        self.assertIn(
            "GOST_THREAD_NODE_SIGNING_KEY=node-signing-secret",
            content,
        )
        self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
        post.assert_called_once()

    def test_service_exec_uses_runtime_toml_without_shell(self) -> None:
        code, _stdout, _stderr = run_cli(
            "profiles",
            "use",
            "luckypool",
            "--miner",
            "srbminer",
            "--no-restart",
            "--config-dir",
            str(self.config_dir),
            "--json",
        )
        self.assertEqual(code, 0)
        miners_dir = self.root / "miners"
        miner_bin = miners_dir / "srbminer/SRBMiner-MULTI"
        miner_bin.parent.mkdir(parents=True)
        miner_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        miner_bin.chmod(0o755)

        with (
            mock.patch("gost_thread.cli.os.chdir") as chdir,
            mock.patch("gost_thread.cli.os.execvpe") as execvpe,
        ):
            code, _stdout, stderr = run_cli(
                "services",
                "exec",
                "pearl-miner",
                "--config-dir",
                str(self.config_dir),
                "--miners-dir",
                str(miners_dir),
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        chdir.assert_called_once()
        executable, arguments, _environment = execvpe.call_args.args
        self.assertTrue(executable.endswith("SRBMiner-MULTI"))
        self.assertEqual(arguments[0], executable)
        self.assertIn("--disable-cpu", arguments)
        self.assertIn("--wallet", arguments)
        self.assertNotIn("sh", executable)


if __name__ == "__main__":
    unittest.main()
