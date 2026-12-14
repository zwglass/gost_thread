"""Tests for node enrollment and local FastAPI service startup."""

from __future__ import annotations

import subprocess
import tempfile
import tomllib
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

import tomli_w

from gost_thread.base_apis.baseapi_node_runtime import (
    GOST_API_SERVICE,
    BaseApiNodeRuntime,
    ensure_node_enrollment,
)
from gost_thread.base_apis.baseapi_status import ServiceStatus
from gost_thread.config import load_app_config

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class NodeRuntimeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        source = PROJECT_ROOT / "configs/config.example.toml"
        document = tomllib.loads(source.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "role": "node",
                "host": "0.0.0.0",
                "port": 8765,
            }
        )
        document["api"]["gateway"].update(
            {
                "url": "https://gateway.example.com:8766",
                "enrollment_code": "shared-key-" + "x" * 32,
                "advertised_endpoint": "https://10.0.0.21:8765",
                "allowed_node_hosts": ["10.0.0.21"],
                "allow_node_http": False,
            }
        )
        self.config_file = self.config_dir / "config.toml"
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        self.config = load_app_config(self.config_file)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_enrollment_uses_shared_key_and_advertised_endpoint(self) -> None:
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "ok": True,
            "data": {
                "node_id": "node-123",
                "node_signing_key": "node-secret-" + "y" * 32,
            },
        }

        with mock.patch(
            "gost_thread.base_apis.baseapi_node_runtime.httpx.post",
            return_value=response,
        ) as post:
            result = ensure_node_enrollment(
                self.config,
                config_dir=self.config_dir,
                backup_dir=self.root / "backups",
                name="worker-a",
            )

        self.assertTrue(result.enrolled)
        self.assertEqual(result.node_id, "node-123")
        self.assertTrue(result.node_auth_file.is_file())
        self.assertEqual(
            result.node_auth_file.stat().st_mode & 0o777,
            0o600,
        )
        self.assertEqual(
            post.call_args.kwargs["json"],
            {
                "code": "shared-key-" + "x" * 32,
                "name": "worker-a",
                "endpoint": "https://10.0.0.21:8765",
            },
        )

    def test_enrollment_derives_loopback_endpoint(self) -> None:
        document = tomllib.loads(
            self.config_file.read_text(encoding="utf-8")
        )
        document["api"].pop("role", None)
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8765,
                "advertised_endpoint": "",
            }
        )
        document["api"]["gateway"]["advertised_endpoint"] = ""
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        config = load_app_config(self.config_file)
        response = mock.Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {
            "ok": True,
            "data": {
                "node_id": "node-123",
                "node_signing_key": "node-secret-" + "y" * 32,
            },
        }

        with mock.patch(
            "gost_thread.base_apis.baseapi_node_runtime.httpx.post",
            return_value=response,
        ) as post:
            ensure_node_enrollment(
                config,
                config_dir=self.config_dir,
                backup_dir=self.root / "backups",
            )

        self.assertEqual(
            post.call_args.kwargs["json"]["endpoint"],
            "http://127.0.0.1:8765",
        )

    def test_api_service_is_installed_started_and_health_checked(self) -> None:
        commands: list[tuple[str, ...]] = []

        def runner(
            arguments: Any,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout, env
            argv = tuple(arguments)
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        runtime = BaseApiNodeRuntime(
            config_dir=self.config_dir,
            project_dir=PROJECT_ROOT,
            api_host="0.0.0.0",
            api_port=8765,
            scope="user",
            systemd_dir=self.root / "systemd",
            use_sudo=False,
            command_runner=runner,
            status_provider=lambda name: ServiceStatus(
                name=name,
                active_state="active",
                sub_state="running",
            ),
            health_probe=lambda _url: True,
        )

        error = runtime.start_api()

        self.assertIsNone(error)
        self.assertTrue(runtime.enabled)
        unit_file = self.root / "systemd" / GOST_API_SERVICE
        self.assertTrue(unit_file.is_file())
        self.assertIn(
            "ExecStart=",
            unit_file.read_text(encoding="utf-8"),
        )
        rendered = unit_file.read_text(encoding="utf-8")
        self.assertIn("api serve --node", rendered)
        self.assertIn(str(self.config_file), rendered)
        self.assertEqual(
            commands,
            [
                ("systemctl", "daemon-reload"),
                ("systemctl", "enable", GOST_API_SERVICE),
                ("systemctl", "start", GOST_API_SERVICE),
            ],
        )

    def test_gateway_service_uses_independent_template_and_mode(self) -> None:
        commands: list[tuple[str, ...]] = []

        def runner(
            arguments: Any,
            *,
            timeout: float,
            env: Any = None,
        ) -> subprocess.CompletedProcess[str]:
            del timeout, env
            argv = tuple(arguments)
            commands.append(argv)
            return subprocess.CompletedProcess(argv, 0, "", "")

        runtime = BaseApiNodeRuntime(
            config_dir=self.config_dir,
            config_file=self.config_file,
            project_dir=PROJECT_ROOT,
            api_host="127.0.0.1",
            api_port=8766,
            scope="user",
            systemd_dir=self.root / "systemd",
            use_sudo=False,
            command_runner=runner,
            status_provider=lambda name: ServiceStatus(
                name=name,
                active_state="active",
                sub_state="running",
            ),
            health_probe=lambda _url: True,
            service_name="gost-thread-gateway-api.service",
            service_template="gost-thread-gateway-api.service",
        )

        error = runtime.start_api()

        self.assertIsNone(error)
        rendered = (
            self.root
            / "systemd/gost-thread-gateway-api.service"
        ).read_text(encoding="utf-8")
        self.assertIn("api serve --gateway", rendered)
        self.assertIn(str(self.config_file), rendered)


if __name__ == "__main__":
    unittest.main()
