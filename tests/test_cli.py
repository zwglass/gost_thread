"""Tests for the local gost-thread CLI adapter."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import tempfile
import tomllib
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

import tomli_w

from gost_thread.base_apis.baseapi_install_gost import (
    GostInstallResult,
    GostInstallStatus,
    GostRole,
)
from gost_thread.base_apis.baseapi_install_miners import (
    MinerInstallPhase,
    MinerInstallProgress,
    MinerInstallResult,
    MinerInstallStatus,
)
from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    MiningStatus,
    ServiceStatus,
)
from gost_thread.base_apis.baseapi_node_runtime import NodeEnrollmentResult
from gost_thread.base_apis.baseapi_switch_profile import ProfileSwitchResult
from gost_thread.base_utils.paths import AppScope, PathLayout
from gost_thread.cli import _sync_user_config_to_system, main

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
        self.environment = mock.patch.dict(
            os.environ,
            {
                "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                "GOST_THREAD_DATA_DIR": str(self.root / "data"),
                "GOST_THREAD_CACHE_DIR": str(self.root / "cache"),
                "GOST_THREAD_STATE_DIR": str(self.root / "state"),
                "GOST_THREAD_LOG_DIR": str(self.root / "log"),
                "GOST_THREAD_RUNTIME_DIR": str(self.root / "run"),
                "GOST_THREAD_MINERS_DIR": str(self.root / "miners"),
                "GOST_THREAD_SYSTEMD_DIR": str(self.root / "systemd"),
                "GOST_THREAD_PROJECT_DIR": str(PROJECT_ROOT),
                "GOST_THREAD_SCOPE": "user",
            },
        )
        self.environment.start()
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.config_dir / "config.toml",
        )
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            self.config_dir / "miners.toml",
        )

    def tearDown(self) -> None:
        self.environment.stop()
        self.temporary.cleanup()

    def common(self) -> tuple[str, ...]:
        return ()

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

    def test_syncs_generated_user_configs_to_system_layout(self) -> None:
        runtime_file = self.config_dir / "runtime.toml"
        runtime_file.write_text(
            'schema_version = 1\nactive_pool = "pearlhash"\n',
            encoding="utf-8",
        )
        target_dir = self.root / "system-config"
        target_dir.mkdir()
        target_layout = PathLayout(
            scope=AppScope.SYSTEM,
            config_dir=target_dir,
            systemd_dir=self.root / "systemd",
        )
        calls: list[tuple[str, ...]] = []

        def runner(
            arguments: Any,
            *,
            timeout: float,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            calls.append(argv)
            self.assertEqual(timeout, 17.0)
            if argv[1:3] == ("install", "-m"):
                shutil.copyfile(argv[-2], argv[-1])
                os.chmod(argv[-1], int(argv[3], 8))
            return subprocess.CompletedProcess(argv, 0, "", "")

        with mock.patch(
            "gost_thread.cli.os.geteuid",
            return_value=1000,
        ):
            source_layout = PathLayout.current()
            copied = _sync_user_config_to_system(
                source_layout,
                target_layout=target_layout,
                timeout=17.0,
                command_runner=runner,
            )

        self.assertEqual(
            copied,
            (
                target_layout.config_file,
                target_layout.miners_catalog_file,
                target_layout.runtime_state_file,
            ),
        )
        self.assertEqual(
            calls,
            [
                (
                    "sudo",
                    "install",
                    "-d",
                    "-m",
                    "0755",
                    str(target_layout.config_dir),
                ),
                (
                    "sudo",
                    "install",
                    "-m",
                    "0600",
                    str(source_layout.config_file),
                    str(target_layout.config_file),
                ),
                (
                    "sudo",
                    "install",
                    "-m",
                    "0644",
                    str(source_layout.miners_catalog_file),
                    str(target_layout.miners_catalog_file),
                ),
                (
                    "sudo",
                    "install",
                    "-m",
                    "0600",
                    str(source_layout.runtime_state_file),
                    str(target_layout.runtime_state_file),
                ),
            ],
        )
        self.assertEqual(
            target_layout.config_file.read_bytes(),
            (self.config_dir / "config.toml").read_bytes(),
        )
        self.assertEqual(
            target_layout.runtime_state_file.read_bytes(),
            runtime_file.read_bytes(),
        )
        self.assertEqual(
            target_layout.config_file.stat().st_mode & 0o777,
            0o600,
        )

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
        )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(
            payload["data"]["miners_dir"],
            str(miners_dir.resolve()),
        )
        self.assertFalse(payload["data"]["miners"][0]["executable"])

    def test_miners_install_reports_progress_to_stderr(self) -> None:
        result = MinerInstallResult(
            miner_id="alpha-miner",
            status=MinerInstallStatus.INSTALLED,
            path=self.root / "miners/alpha-miner/alpha-miner",
            version="fixed",
            message="Installed alpha-miner",
        )
        installer = mock.Mock()
        installer.miner_ids = ("alpha-miner",)
        installer.install_miners.return_value = (result,)

        def install_miners(
            _miner_ids: tuple[str, ...],
            *,
            update: bool,
        ) -> tuple[MinerInstallResult, ...]:
            self.assertFalse(update)
            callback = installer_class.call_args.kwargs["progress_callback"]
            self.assertIsNotNone(callback)
            for event in (
                MinerInstallProgress(
                    miner_id="alpha-miner",
                    phase=MinerInstallPhase.CHECKING,
                ),
                MinerInstallProgress(
                    miner_id="alpha-miner",
                    phase=MinerInstallPhase.DOWNLOADING,
                    downloaded_bytes=50,
                    total_bytes=100,
                ),
                MinerInstallProgress(
                    miner_id="alpha-miner",
                    phase=MinerInstallPhase.VERIFYING,
                ),
                MinerInstallProgress(
                    miner_id="alpha-miner",
                    phase=MinerInstallPhase.COMPLETED,
                    message="Installed alpha-miner",
                ),
            ):
                callback(event)
            return (result,)

        with mock.patch(
            "gost_thread.cli.BaseApiInstallMiners",
            return_value=installer,
        ) as installer_class:
            installer.install_miners.side_effect = install_miners
            code, stdout, stderr = run_cli(
                "miners",
                "install",
                "alpha-miner",
                *self.common(),
            )

        self.assertEqual(code, 0)
        self.assertIn("MINER", stdout)
        self.assertIn("Installed alpha-miner", stderr)
        self.assertIn("[1/1] alpha-miner: checking", stderr)
        self.assertIn("50 B / 100 B (50%)", stderr)
        self.assertIn("verifying download", stderr)
        installer.install_miners.assert_called_once_with(
            ("alpha-miner",),
            update=False,
        )

    def test_miners_install_json_does_not_request_progress(self) -> None:
        result = MinerInstallResult(
            miner_id="alpha-miner",
            status=MinerInstallStatus.UNCHANGED,
            path=self.root / "miners/alpha-miner/alpha-miner",
        )
        installer = mock.Mock()
        installer.miner_ids = ("alpha-miner",)
        installer.install_miners.return_value = (result,)

        with mock.patch(
            "gost_thread.cli.BaseApiInstallMiners",
            return_value=installer,
        ) as installer_class:
            code, stdout, stderr = run_cli(
                "miners",
                "install",
                "alpha-miner",
                "--json",
                *self.common(),
            )

        payload = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(payload["ok"])
        self.assertEqual(stderr, "")
        self.assertIsNone(
            installer_class.call_args.kwargs["progress_callback"]
        )

    def test_miners_install_copies_project_configs_before_loading_catalog(
        self,
    ) -> None:
        project_dir = self.root / "project"
        config_source = project_dir / "configs/config.toml"
        config_source.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            config_source,
        )
        config_source.write_text(
            config_source.read_text(encoding="utf-8") + "\n# project source\n",
            encoding="utf-8",
        )

        miners_source = project_dir / "configs/miners.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            miners_source,
        )
        miners_source.write_text(
            miners_source.read_text(encoding="utf-8") + "\n# project source\n",
            encoding="utf-8",
        )

        config_destination = self.config_dir / "config.toml"
        miners_destination = self.config_dir / "miners.toml"
        self.assertNotEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )
        self.assertNotEqual(
            miners_destination.read_bytes(),
            miners_source.read_bytes(),
        )

        result = MinerInstallResult(
            miner_id="wildrig",
            status=MinerInstallStatus.UNCHANGED,
            path=self.root / "miners/wildrig/wildrig-ng",
        )
        installer = mock.Mock()
        installer.install_miners.return_value = (result,)

        def create_installer(**_kwargs: object) -> mock.Mock:
            self.assertEqual(
                config_destination.read_bytes(),
                config_source.read_bytes(),
            )
            self.assertEqual(
                miners_destination.read_bytes(),
                miners_source.read_bytes(),
            )
            self.assertEqual(config_destination.stat().st_mode & 0o777, 0o600)
            self.assertEqual(miners_destination.stat().st_mode & 0o777, 0o644)
            return installer

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch(
                "gost_thread.cli.BaseApiInstallMiners",
                side_effect=create_installer,
            ),
            mock.patch(
                "gost_thread.cli._sync_user_config_to_system",
                return_value=(),
            ) as sync_system,
        ):
            code, _stdout, stderr = run_cli(
                "miners",
                "install",
                "wildrig",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        installer.install_miners.assert_called_once_with(
            ("wildrig",),
            update=False,
        )
        sync_system.assert_called_once()

    def test_miners_install_service_uses_path_layout_config_dir(self) -> None:
        result = MinerInstallResult(
            miner_id="alpha-miner",
            status=MinerInstallStatus.UNCHANGED,
            path=self.root / "miners/alpha-miner/alpha-miner",
        )
        systemd_dir = self.root / "systemd"
        installer = mock.Mock()
        installer.miner_ids = ("alpha-miner",)
        installer.install_miners.return_value = (result,)
        installer.install_service.return_value.to_dict.return_value = {
            "unit_file": str(systemd_dir / "pearl-miner.service"),
        }

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_CONFIG_DIR": str(self.config_dir)},
            ),
            mock.patch(
                "gost_thread.cli.BaseApiInstallMiners",
                return_value=installer,
            ),
        ):
            code, _stdout, _stderr = run_cli(
                "miners",
                "install",
                "alpha-miner",
                "--install-service",
            )

        self.assertEqual(code, 0)
        installer.install_service.assert_called_once_with(
            systemd_dir=systemd_dir.resolve(),
            systemctl_command=None,
            use_sudo=False,
            timeout=30.0,
        )

    def test_services_install_uses_path_layout_without_config_dir(self) -> None:
        expected = GostInstallResult(
            status=GostInstallStatus.CONFIG_ONLY,
            role=GostRole.CLIENT,
            gost_bin=self.root / "bin/gost",
            config_dir=self.config_dir.resolve(),
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_CONFIG_DIR": str(self.config_dir)},
            ),
            mock.patch(
                "gost_thread.cli.install_gost",
                return_value=expected,
            ) as install,
        ):
            code, _stdout, stderr = run_cli(
                "services",
                "install",
                "--role",
                "client",
                "--no-systemd",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        install.assert_called_once_with(
            role="client",
            no_systemd=True,
            config_dir=self.config_dir.resolve(),
            project_dir=PROJECT_ROOT,
            template_dir=PROJECT_ROOT / "configs",
            systemd_dir=(self.root / "systemd").resolve(),
            systemd_template_dir=PROJECT_ROOT / "systemd",
            systemctl_command=None,
            timeout=30.0,
        )

    def test_services_install_updates_project_config_before_install(
        self,
    ) -> None:
        project_dir = self.root / "project"
        config_source = project_dir / "configs/config.toml"
        config_source.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            config_source,
        )
        document = tomllib.loads(config_source.read_text(encoding="utf-8"))
        document["app"]["worker_name"] = "project-source"
        config_source.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        config_destination = self.config_dir / "config.toml"
        expected = GostInstallResult(
            status=GostInstallStatus.CONFIG_ONLY,
            role=GostRole.CLIENT,
            gost_bin=self.root / "bin/gost",
            config_dir=self.config_dir.resolve(),
        )

        def install(**_kwargs: object) -> GostInstallResult:
            self.assertEqual(
                config_destination.read_bytes(),
                config_source.read_bytes(),
            )
            return expected

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch(
                "gost_thread.cli.install_gost",
                side_effect=install,
            ),
        ):
            code, _stdout, stderr = run_cli(
                "services",
                "install",
                "--role",
                "client",
                "--no-systemd",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )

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
        ), mock.patch(
            "gost_thread.cli._sync_user_config_to_system",
            return_value=(),
        ) as sync_system:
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
        sync_system.assert_called_once()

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
        self.assertEqual(
            [call.kwargs["timeout"] for call in manage.call_args_list],
            [60.0, 60.0],
        )

    def test_config_validate_and_redacted_show(self) -> None:
        code, stdout, _stderr = run_cli(
            "config",
            "validate",
            "--json",
        )
        validated = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertTrue(validated["data"]["valid"])

        code, stdout, _stderr = run_cli(
            "config",
            "show",
            "--json",
        )
        shown = json.loads(stdout)
        self.assertEqual(code, 0)
        self.assertEqual(shown["data"]["gost"]["client"]["password"], "***")
        self.assertNotIn("CHANGE_ME_PASSWORD", stdout)
        self.assertNotIn("prl1p22", stdout)

    def test_api_serve_rejects_explicit_config_paths(self) -> None:
        for option in ("--config-dir", "--config-file"):
            with self.subTest(option=option):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    main(
                        (
                            "api",
                            "serve",
                            option,
                            str(self.config_dir),
                        )
                    )

                self.assertEqual(raised.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())

    def test_api_serve_copies_project_configs_before_loading(self) -> None:
        project_dir = self.root / "project"
        config_source = project_dir / "configs/config.toml"
        config_source.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            config_source,
        )
        document = tomllib.loads(config_source.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "host": "127.0.0.1",
                "port": 9876,
            }
        )
        config_source.write_text(tomli_w.dumps(document), encoding="utf-8")

        miners_source = project_dir / "configs/miners.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            miners_source,
        )
        miners_source.write_text(
            miners_source.read_text(encoding="utf-8") + "\n# project source\n",
            encoding="utf-8",
        )

        config_destination = self.config_dir / "config.toml"
        miners_destination = self.config_dir / "miners.toml"
        self.assertNotEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )
        self.assertNotEqual(
            miners_destination.read_bytes(),
            miners_source.read_bytes(),
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch("uvicorn.run") as uvicorn_run,
            mock.patch("gost_thread.http_api.create_app") as create_app,
        ):
            code, _stdout, stderr = run_cli("api", "serve")

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )
        self.assertEqual(
            miners_destination.read_bytes(),
            miners_source.read_bytes(),
        )
        self.assertEqual(config_destination.stat().st_mode & 0o777, 0o600)
        self.assertEqual(miners_destination.stat().st_mode & 0o777, 0o644)
        self.assertEqual(create_app.call_args.args[0].role.value, "standalone")
        uvicorn_run.assert_called_once_with(
            create_app.return_value,
            host="127.0.0.1",
            port=9876,
            log_level="info",
            access_log=True,
        )

    def test_config_migrate_upgrades_v1_role_sections(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["schema_version"] = 1
        document["api"].update(
            {
                "host": "0.0.0.0",
                "port": 8766,
                "role": "gateway",
                "gateway": {
                    "url": "https://gateway.example:8766",
                    "enrollment_code": "shared-" + "x" * 32,
                    "signing_key": "s" * 32,
                    "allowed_node_hosts": ["127.0.0.1"],
                },
            }
        )
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")

        code, stdout, stderr = run_cli(
            "config",
            "migrate",
            "--config",
            str(config_path),
            "--json",
        )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        payload = json.loads(stdout)
        self.assertEqual(payload["data"]["previous_version"], 1)
        self.assertEqual(payload["data"]["current_version"], 2)
        migrated = tomllib.loads(config_path.read_text(encoding="utf-8"))
        self.assertNotIn("role", migrated["api"])
        self.assertTrue(migrated["api"]["gateway"]["enabled"])
        self.assertEqual(
            migrated["api"]["enrollment"]["code"],
            "shared-" + "x" * 32,
        )

    def test_api_serve_explicit_config_skips_project_copy(self) -> None:
        project_dir = self.root / "project"
        project_config = project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            project_config,
        )
        explicit_dir = self.root / "explicit"
        explicit_dir.mkdir()
        explicit_config = explicit_dir / "node.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            explicit_config,
        )
        document = tomllib.loads(explicit_config.read_text(encoding="utf-8"))
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 9876,
                "gateway_url": "https://gateway.example:8766",
            }
        )
        explicit_config.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        explicit_config.chmod(0o600)
        (explicit_dir / "node-auth.toml").write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "gateway_url": "https://gateway.example:8766",
                    "node_id": "node-123",
                    "signing_key": "node-" + "x" * 32,
                }
            ),
            encoding="utf-8",
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch("uvicorn.run"),
            mock.patch("gost_thread.http_api.create_app") as create_app,
        ):
            code, _stdout, stderr = run_cli(
                "api",
                "serve",
                "--node",
                "--config",
                str(explicit_config),
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertNotEqual(
            explicit_config.read_bytes(),
            project_config.read_bytes(),
        )
        create_app.assert_called_once()

    def test_api_start_gateway_updates_only_explicit_config(self) -> None:
        project_dir = self.root / "project"
        project_config = project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            project_config,
        )
        explicit_dir = self.root / "gateway"
        explicit_dir.mkdir()
        explicit_config = explicit_dir / "gateway.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            explicit_config,
        )
        document = tomllib.loads(explicit_config.read_text(encoding="utf-8"))
        document["api"]["gateway"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8766,
                "ssl_certfile": "",
                "ssl_keyfile": "",
            }
        )
        document["api"]["enrollment"]["code"] = ""
        explicit_config.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        runtime = mock.Mock()
        runtime.start_api.return_value = None

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch(
                "gost_thread.cli.BaseApiNodeRuntime",
                return_value=runtime,
            ),
        ):
            code, _stdout, stderr = run_cli(
                "api",
                "start",
                "gateway",
                "--config",
                str(explicit_config),
                "--no-sudo",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        persisted = tomllib.loads(
            explicit_config.read_text(encoding="utf-8")
        )
        self.assertGreaterEqual(
            len(persisted["api"]["enrollment"]["code"]),
            32,
        )
        project = tomllib.loads(project_config.read_text(encoding="utf-8"))
        self.assertEqual(project["api"]["enrollment"]["code"], "")

    def test_path_options_are_not_public_cli_interface(self) -> None:
        cases = (
            ("status", "--scope", "system"),
            ("install", "--config-dir", "/tmp/config"),
            ("start", "--project-dir", "/tmp/project"),
            ("miners", "status", "--miners-dir", "/tmp/miners"),
            ("config", "show", "--config-file", "/tmp/config.toml"),
        )
        for arguments in cases:
            with self.subTest(arguments=arguments):
                stderr = io.StringIO()
                with redirect_stderr(stderr), self.assertRaises(SystemExit) as raised:
                    main(arguments)

                self.assertEqual(raised.exception.code, 2)
                self.assertIn("unrecognized arguments", stderr.getvalue())

    def test_top_level_install_uses_current_path_layout(self) -> None:
        expected = GostInstallResult(
            status=GostInstallStatus.CONFIG_ONLY,
            role=GostRole.CLIENT,
            gost_bin=self.root / "bin/gost",
            config_dir=self.config_dir.resolve(),
        )
        with (
            mock.patch(
                "gost_thread.cli.install_gost",
                return_value=expected,
            ) as install,
            mock.patch(
                "gost_thread.cli._run_miner_install",
                return_value=0,
            ) as install_miners,
        ):
            code, stdout, stderr = run_cli(
                "install",
                "--role",
                "client",
                "--no-systemd",
                "--json",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertTrue(json.loads(stdout)["ok"])
        install.assert_called_once_with(
            role="client",
            no_systemd=True,
            config_dir=self.config_dir.resolve(),
            project_dir=PROJECT_ROOT,
            template_dir=PROJECT_ROOT / "configs",
            systemd_dir=(self.root / "systemd").resolve(),
            systemd_template_dir=PROJECT_ROOT / "systemd",
            systemctl_command=None,
            timeout=30.0,
        )
        self.assertFalse(
            install_miners.call_args.kwargs["install_service"]
        )

    def test_api_serve_reads_runtime_settings_from_config_file(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "host": "0.0.0.0",
                "port": 8766,
                "log_level": "debug",
                "access_log": False,
                "role": "gateway",
                "systemctl": "/usr/bin/systemctl",
                "cors_origins": ["https://app.example"],
                "api_token": "",
            }
        )
        document["api"]["gateway"]["oidc"].update(
            {
                "issuer": "https://id.example.com/realms/main",
                "audience": "gost-thread-gateway",
                "ca_bundle": "",
            }
        )
        document["api"]["gateway"].update(
            {
                "ssl_certfile": "",
                "ssl_keyfile": "",
                "signing_key": "x" * 32,
                "allowed_node_hosts": ["10.0.0.21"],
            }
        )
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                    "GOST_THREAD_SCOPE": "user",
                    "GOST_THREAD_STATE_DIR": str(self.root / "state"),
                },
            ),
            mock.patch("uvicorn.run") as uvicorn_run,
            mock.patch("gost_thread.http_api.create_app") as create_app,
        ):
            code, _stdout, stderr = run_cli(
                "api",
                "serve",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        settings = create_app.call_args.args[0]
        self.assertEqual(settings.role.value, "gateway")
        self.assertEqual(settings.oidc_issuer, "https://id.example.com/realms/main")
        self.assertEqual(settings.gateway_allowed_node_hosts, ("10.0.0.21",))
        self.assertEqual(settings.systemctl_command, "/usr/bin/systemctl")
        persisted = tomllib.loads(config_path.read_text(encoding="utf-8"))
        enrollment_code = persisted["api"]["enrollment"]["code"]
        self.assertGreaterEqual(len(enrollment_code), 32)
        self.assertEqual(
            settings.gateway_enrollment_code,
            enrollment_code,
        )
        uvicorn_run.assert_called_once_with(
            create_app.return_value,
            host="0.0.0.0",
            port=8766,
            log_level="debug",
            access_log=False,
        )

    def test_api_serve_supports_direct_https_and_custom_oidc_ca(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "role": "gateway",
                "cors_origins": ["https://app.example"],
            }
        )
        document["api"]["gateway"]["oidc"].update(
            {
                "issuer": "https://id.example.com/realms/main",
                "audience": "gost-thread-gateway",
                "ca_bundle": "tls/idp-ca.pem",
            }
        )
        document["api"]["gateway"].update(
            {
                "host": "0.0.0.0",
                "port": 8766,
                "ssl_certfile": "tls/server.crt",
                "ssl_keyfile": "tls/server.key",
                "signing_key": "x" * 32,
                "allowed_node_hosts": ["10.0.0.21"],
            }
        )
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
        tls_dir = self.config_dir / "tls"
        tls_dir.mkdir()
        for name in ("server.crt", "server.key", "idp-ca.pem"):
            (tls_dir / name).write_text("test", encoding="utf-8")

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                    "GOST_THREAD_SCOPE": "user",
                },
            ),
            mock.patch("uvicorn.run") as uvicorn_run,
            mock.patch("gost_thread.http_api.create_app") as create_app,
        ):
            code, _stdout, stderr = run_cli("api", "serve")

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        settings = create_app.call_args.args[0]
        self.assertEqual(
            settings.oidc_ca_bundle,
            (tls_dir / "idp-ca.pem").resolve(),
        )
        uvicorn_run.assert_called_once_with(
            create_app.return_value,
            host="0.0.0.0",
            port=8766,
            log_level="info",
            access_log=True,
            ssl_certfile=str((tls_dir / "server.crt").resolve()),
            ssl_keyfile=str((tls_dir / "server.key").resolve()),
        )

    def test_api_start_all_manages_separate_node_and_gateway_services(
        self,
    ) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8765,
            }
        )
        document["api"]["gateway"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8766,
                "ssl_certfile": "",
                "ssl_keyfile": "",
            }
        )
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
        runtimes = [mock.Mock(), mock.Mock()]
        for runtime in runtimes:
            runtime.start_api.return_value = None

        with mock.patch(
            "gost_thread.cli.BaseApiNodeRuntime",
            side_effect=runtimes,
        ) as runtime_class:
            code, stdout, stderr = run_cli(
                "api",
                "start",
                "all",
                "--no-sudo",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("node, gateway", stdout)
        self.assertEqual(runtime_class.call_count, 2)
        self.assertEqual(
            runtime_class.call_args_list[0].kwargs["service_name"],
            "gost-thread-api.service",
        )
        self.assertEqual(
            runtime_class.call_args_list[1].kwargs["service_name"],
            "gost-thread-gateway-api.service",
        )
        self.assertEqual(
            runtime_class.call_args_list[1].kwargs["service_template"],
            "gost-thread-gateway-api.service",
        )

    def test_api_serve_requires_mode_when_both_roles_are_enabled(
        self,
    ) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["node"]["enabled"] = True
        document["api"]["gateway"]["enabled"] = True
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")

        code, stdout, stderr = run_cli("api", "serve")

        self.assertEqual(code, 1)
        self.assertEqual(stdout, "")
        self.assertIn("api serve --node", stderr)
        self.assertIn("api serve --gateway", stderr)

    def test_node_up_enrolls_and_starts_only_node_api(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8765,
                "gateway_url": "https://gateway.example:8766",
                "advertised_endpoint": "http://127.0.0.1:8765",
            }
        )
        document["api"]["enrollment"]["code"] = "shared-" + "k" * 32
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
        enrollment = NodeEnrollmentResult(
            node_id="node-123",
            gateway_url="https://gateway.example:8766",
            node_auth_file=self.config_dir / "node-auth.toml",
            enrolled=True,
        )
        runtime = mock.Mock()
        runtime.start_api.return_value = None

        with (
            mock.patch(
                "gost_thread.cli.ensure_node_enrollment",
                return_value=enrollment,
            ) as enroll,
            mock.patch(
                "gost_thread.cli.BaseApiNodeRuntime",
                return_value=runtime,
            ) as runtime_class,
        ):
            code, stdout, stderr = run_cli(
                "node",
                "up",
                "--no-sudo",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertIn("Node API started for node-123", stdout)
        enroll.assert_called_once()
        runtime.start_api.assert_called_once_with()
        self.assertEqual(
            runtime_class.call_args.kwargs["service_name"],
            "gost-thread-api.service",
        )

    def test_api_serve_persists_generated_enrollment_code_in_project(
        self,
    ) -> None:
        project_dir = self.root / "project"
        project_config = project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            project_config,
        )
        document = tomllib.loads(project_config.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "host": "127.0.0.1",
                "port": 9876,
                "role": "gateway",
                "cors_origins": ["https://app.example"],
                "api_token": "",
            }
        )
        document["api"]["gateway"]["oidc"].update(
            {
                "issuer": "https://id.example.com/realms/main",
                "audience": "gost-thread-gateway",
                "ca_bundle": "",
            }
        )
        document["api"]["gateway"].update(
            {
                "host": "127.0.0.1",
                "port": 9876,
                "enrollment_code": "",
                "signing_key": "x" * 32,
                "allowed_node_hosts": ["10.0.0.21"],
            }
        )
        project_config.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        project_config.chmod(0o640)
        destination = self.config_dir / "config.toml"

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_PROJECT_DIR": str(project_dir)},
            ),
            mock.patch("uvicorn.run"),
            mock.patch("gost_thread.http_api.create_app"),
        ):
            first_code, _stdout, first_stderr = run_cli("api", "serve")
            generated = tomllib.loads(
                project_config.read_text(encoding="utf-8")
            )["api"]["enrollment"]["code"]
            second_code, _stdout, second_stderr = run_cli("api", "serve")

        persisted = tomllib.loads(destination.read_text(encoding="utf-8"))
        project_persisted = tomllib.loads(
            project_config.read_text(encoding="utf-8")
        )
        self.assertEqual(first_code, 0)
        self.assertEqual(first_stderr, "")
        self.assertEqual(second_code, 0)
        self.assertEqual(second_stderr, "")
        self.assertGreaterEqual(len(generated), 32)
        self.assertEqual(
            persisted["api"]["enrollment"]["code"],
            generated,
        )
        self.assertEqual(
            project_persisted["api"]["enrollment"]["code"],
            generated,
        )
        self.assertEqual(project_config.stat().st_mode & 0o777, 0o640)

    def test_api_serve_cli_options_override_config_file(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["api_token"] = "test-token"
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                "GOST_THREAD_SCOPE": "user",
                "GOST_THREAD_ROLE": "gateway",
                "GOST_THREAD_API_TOKEN": "environment-token",
            },
        ):
            with (
                mock.patch("uvicorn.run") as uvicorn_run,
                mock.patch("gost_thread.http_api.create_app") as create_app,
            ):
                code, _stdout, stderr = run_cli(
                    "api",
                    "serve",
                    "--host",
                    "127.0.0.2",
                    "--port",
                    "9876",
                    "--log-level",
                    "warning",
                    "--no-access-log",
                )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        settings = create_app.call_args.args[0]
        self.assertEqual(settings.role.value, "standalone")
        self.assertEqual(settings.api_token, "test-token")
        uvicorn_run.assert_called_once_with(
            create_app.return_value,
            host="127.0.0.2",
            port=9876,
            log_level="warning",
            access_log=False,
        )

    def test_api_serve_loads_node_authentication_file(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "host": "0.0.0.0",
                "role": "node",
            }
        )
        document["api"]["gateway"]["url"] = "https://gateway.example.com:8766"
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
        (self.config_dir / "node-auth.toml").write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "gateway_url": "https://gateway.example.com:8766",
                    "node_id": "node-123",
                    "signing_key": "derived-node-signing-key",
                }
            ),
            encoding="utf-8",
        )

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                    "GOST_THREAD_SCOPE": "user",
                },
            ),
            mock.patch("uvicorn.run") as uvicorn_run,
            mock.patch("gost_thread.http_api.create_app") as create_app,
        ):
            code, _stdout, stderr = run_cli(
                "api",
                "serve",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        settings = create_app.call_args.args[0]
        self.assertEqual(settings.role.value, "node")
        self.assertEqual(settings.node_id, "node-123")
        self.assertEqual(settings.node_signing_key, "derived-node-signing-key")
        self.assertEqual(
            settings.gateway_url,
            "https://gateway.example.com:8766",
        )
        uvicorn_run.assert_called_once()

    def test_api_serve_node_role_requires_node_authentication_file(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["role"] = "node"
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")

        with mock.patch.dict(
            os.environ,
            {
                "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                "GOST_THREAD_SCOPE": "user",
            },
        ):
            code, _stdout, stderr = run_cli(
                "api",
                "serve",
            )

        self.assertEqual(code, 1)
        self.assertIn("node-auth.toml", stderr)

    def test_miners_start_is_independent_from_node_config(self) -> None:
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "role": "node",
                "host": "0.0.0.0",
                "port": 8765,
                "use_sudo": False,
            }
        )
        document["api"]["gateway"].update(
            {
                "url": "https://gateway.example.com:8766",
                "enrollment_code": "shared-" + "k" * 32,
                "advertised_endpoint": "https://10.0.0.21:8765",
            }
        )
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
        enrollment = NodeEnrollmentResult(
            node_id="node-123",
            gateway_url="https://gateway.example.com:8766",
            node_auth_file=self.config_dir / "node-auth.toml",
            enrolled=True,
        )
        api_runtime = mock.Mock()
        api_runtime.start_api.return_value = None

        with (
            mock.patch(
                "gost_thread.cli.ensure_node_enrollment",
                return_value=enrollment,
            ) as enroll,
            mock.patch(
                "gost_thread.cli.BaseApiNodeRuntime",
                return_value=api_runtime,
            ) as runtime_class,
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners._switch_profile",
                return_value=(True, None),
            ),
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners.restart_client",
                return_value=(mock.Mock(succeeded=True), mock.Mock(succeeded=True)),
            ),
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners.client_is_ready",
                return_value=(True, None),
            ),
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners.service_exists",
                return_value=True,
            ),
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners.run_systemctl",
                return_value=mock.Mock(succeeded=True),
            ),
            mock.patch(
                "gost_thread.cli.BaseApiStartMiners.get_service_status",
                return_value=running_service("pearl-miner.service"),
            ),
        ):
            code, stdout, stderr = run_cli(
                "miners",
                "start",
                "--pool",
                "peryn",
                "--miner",
                "onezerominer",
            )

        self.assertEqual(code, 0)
        self.assertIn("Started pearl-miner.service", stdout)
        self.assertEqual(stderr, "")
        enroll.assert_not_called()
        runtime_class.assert_not_called()

    def test_miners_start_uses_path_layout_without_config_dir_argument(
        self,
    ) -> None:
        result = mock.Mock(
            succeeded=True,
            message="Started pearl-miner.service",
            error=None,
        )

        with (
            mock.patch.dict(
                os.environ,
                {"GOST_THREAD_CONFIG_DIR": str(self.config_dir)},
            ),
            mock.patch("gost_thread.cli.BaseApiStartMiners") as start_class,
        ):
            start_class.return_value.start_miner.return_value = result
            code, _stdout, stderr = run_cli(
                "miners",
                "start",
                "--pool",
                "peryn",
                "--miner",
                "onezerominer",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            start_class.call_args.kwargs["runtime_file"],
            self.config_dir.resolve() / "runtime.toml",
        )
        self.assertEqual(
            start_class.call_args.kwargs["config_dir"],
            self.config_dir.resolve(),
        )
        self.assertEqual(start_class.call_args.kwargs["timeout"], 60.0)
        syncer = start_class.call_args.kwargs["configuration_syncer"]
        self.assertIsNotNone(syncer)
        with mock.patch(
            "gost_thread.cli._sync_user_config_to_system",
            return_value=(),
        ) as sync_system:
            syncer()
        sync_system.assert_called_once()

    def test_top_level_start_and_stop_use_standard_handlers(self) -> None:
        start_result = mock.Mock(
            succeeded=True,
            message="Started pearl-miner.service",
            error=None,
        )
        stop_result = mock.Mock(
            succeeded=True,
            message="Stopped pearl-miner.service",
            error=None,
        )
        with mock.patch(
            "gost_thread.cli.BaseApiStartMiners",
        ) as start_class:
            start_class.return_value.start_miner.return_value = start_result
            start_code, start_stdout, start_stderr = run_cli(
                "start",
                "--pool",
                "peryn",
                "--miner",
                "onezerominer",
            )

        with mock.patch(
            "gost_thread.cli.stop_miner",
            return_value=stop_result,
        ) as stop:
            stop_code, stop_stdout, stop_stderr = run_cli("stop")

        self.assertEqual(start_code, 0)
        self.assertEqual(start_stdout, "Started pearl-miner.service\n")
        self.assertEqual(start_stderr, "")
        self.assertEqual(stop_code, 0)
        self.assertEqual(stop_stdout, "Stopped pearl-miner.service\n")
        self.assertEqual(stop_stderr, "")
        self.assertEqual(stop.call_args.kwargs["timeout"], 60.0)

    def test_miners_start_overwrites_path_layout_config_from_project(
        self,
    ) -> None:
        project_dir = self.root / "project"
        config_source = project_dir / "configs/config.toml"
        config_source.parent.mkdir(parents=True)
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            config_source,
        )
        document = tomllib.loads(config_source.read_text(encoding="utf-8"))
        document["gost"]["client"]["server"] = "project.example.com:8443"
        config_source.write_text(tomli_w.dumps(document), encoding="utf-8")

        miners_source = project_dir / "configs/miners.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            miners_source,
        )
        miners_source.write_text(
            miners_source.read_text(encoding="utf-8") + "\n# project source\n",
            encoding="utf-8",
        )

        config_destination = self.config_dir / "config.toml"
        miners_destination = self.config_dir / "miners.toml"
        self.assertNotEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )
        self.assertNotEqual(
            miners_destination.read_bytes(),
            miners_source.read_bytes(),
        )
        result = mock.Mock(
            succeeded=True,
            message="Started pearl-miner.service",
            error=None,
        )

        with (
            mock.patch.dict(
                os.environ,
                {
                    "GOST_THREAD_CONFIG_DIR": str(self.config_dir),
                    "GOST_THREAD_PROJECT_DIR": str(project_dir),
                },
            ),
            mock.patch("gost_thread.cli.BaseApiStartMiners") as start_class,
        ):
            start_class.return_value.start_miner.return_value = result
            code, _stdout, stderr = run_cli(
                "miners",
                "start",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertEqual(
            config_destination.read_bytes(),
            config_source.read_bytes(),
        )
        self.assertEqual(
            miners_destination.read_bytes(),
            miners_source.read_bytes(),
        )
        self.assertEqual(
            config_destination.stat().st_mode & 0o777,
            0o600,
        )
        self.assertEqual(
            miners_destination.stat().st_mode & 0o777,
            0o644,
        )
        self.assertEqual(
            start_class.call_args.kwargs["config_dir"],
            self.config_dir.resolve(),
        )

    def test_gateway_enroll_writes_private_node_authentication(self) -> None:
        credentials = self.config_dir / "node-auth.toml"
        config_path = self.config_dir / "config.toml"
        document = tomllib.loads(config_path.read_text(encoding="utf-8"))
        document["api"]["gateway"]["url"] = "https://10.0.0.20:8766"
        config_path.write_text(tomli_w.dumps(document), encoding="utf-8")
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
                "--code",
                "one-time-code",
                "--name",
                "worker-a",
                "--endpoint",
                "http://10.0.0.21:8765",
                "--json",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        self.assertNotIn("node-signing-secret", stdout)
        self.assertIn("node-123", stdout)
        payload = json.loads(stdout)
        self.assertEqual(
            payload["data"]["node_auth_file"],
            str(credentials.resolve()),
        )
        content = credentials.read_text(encoding="utf-8")
        document = tomllib.loads(content)
        self.assertEqual(document["gateway_url"], "https://10.0.0.20:8766")
        self.assertEqual(document["node_id"], "node-123")
        self.assertEqual(document["signing_key"], "node-signing-secret")
        self.assertEqual(credentials.stat().st_mode & 0o777, 0o600)
        post.assert_called_once()
        self.assertEqual(
            post.call_args.args[0],
            "https://10.0.0.20:8766/api/v1/gateway/enroll",
        )

    def test_service_exec_gost_client_uses_generated_runtime(self) -> None:
        code, _stdout, stderr = run_cli(
            "profiles",
            "use",
            "peryn",
            "--miner",
            "onezerominer",
            "--no-restart",
            "--json",
        )
        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")

        with (
            mock.patch(
                "gost_thread.cli.BaseApiInstallGost"
            ) as installer,
            mock.patch("gost_thread.cli.os.execvpe") as execvpe,
        ):
            installer.return_value.get_gost_bin_path.return_value = (
                Path("/tmp/gost")
            )
            code, _stdout, stderr = run_cli(
                "services",
                "exec",
                "gost-client",
            )

        self.assertEqual(code, 0)
        self.assertEqual(stderr, "")
        executable, arguments, _environment = execvpe.call_args.args
        self.assertEqual(executable, "/tmp/gost")
        self.assertEqual(
            arguments,
            [
                "/tmp/gost",
                "-L=tcp://127.0.0.1:3333/pool.peryn.ai:3333",
                "-F=relay+tls://gostuser:CHANGE_ME_PASSWORD@"
                "YOUR_SERVER_IP_OR_DOMAIN:8443",
            ],
        )

    def test_service_exec_gost_client_requires_runtime(self) -> None:
        with mock.patch("gost_thread.cli.os.execvpe") as execvpe:
            code, _stdout, stderr = run_cli(
                "services",
                "exec",
                "gost-client",
            )

        self.assertEqual(code, 1)
        self.assertIn("Runtime state not found", stderr)
        self.assertIn("miners start", stderr)
        execvpe.assert_not_called()

    def test_service_exec_uses_runtime_toml_without_shell(self) -> None:
        code, _stdout, _stderr = run_cli(
            "profiles",
            "use",
            "luckypool",
            "--miner",
            "srbminer",
            "--no-restart",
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
