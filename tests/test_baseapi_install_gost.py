"""Tests for the native GOST configuration installer API."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from typing import Any, Sequence
from unittest import mock

from gost_thread.base_apis.baseapi_install_gost import (
    BaseApiInstallGost,
    GostBinNotExecutableError,
    GostInstallStatus,
    GostRole,
    get_gost_bin_path,
    get_gost_bin_path_info,
)
from gost_thread.base_apis.baseapi_status import (
    GOST_CLIENT_SERVICE,
    GOST_SERVER_SERVICE,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class BaseApiInstallGostTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.project_dir = self.root / "project"
        self.template_dir = self.project_dir / "configs"
        self.systemd_template_dir = self.project_dir / "systemd"
        self.template_dir.mkdir(parents=True)
        self.systemd_template_dir.mkdir()
        self.config_dir = self.root / "config"
        self.systemd_dir = self.root / "systemd"
        self.gost_bin = self.root / "bin/gost"
        self.gost_bin.parent.mkdir()
        self.gost_bin.write_text("#!/bin/sh\n", encoding="utf-8")
        self.gost_bin.chmod(0o755)

        (self.template_dir / "config.example.toml").write_text(
            'schema_version = 1\n[app]\nrole = "client"\n',
            encoding="utf-8",
        )
        (self.template_dir / "miners.example.toml").write_text(
            "schema_version = 1\n",
            encoding="utf-8",
        )
        for name in (
            "gost-server.toml.service",
            "gost-client.toml.service",
        ):
            (self.systemd_template_dir / name).write_text(
                (
                    "[Service]\n"
                    f"ExecStart=@PYTHON@ -m gost_thread "
                    f"services exec {name.removesuffix('.toml.service')}\n"
                ),
                encoding="utf-8",
            )

        self.commands: list[tuple[str, ...]] = []

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def command_runner(
        self,
        arguments: Sequence[str],
        *,
        timeout: float,
        env: Any = None,
    ) -> subprocess.CompletedProcess[str]:
        self.assertGreater(timeout, 0)
        self.assertIsNone(env)
        argv = tuple(arguments)
        self.commands.append(argv)
        if argv[-2:] == ("disable", GOST_CLIENT_SERVICE):
            return subprocess.CompletedProcess(argv, 1, "", "not enabled")
        return subprocess.CompletedProcess(argv, 0, "", "")

    def installer(self, **overrides: Any) -> BaseApiInstallGost:
        values = {
            "config_dir": self.config_dir,
            "project_dir": self.project_dir,
            "template_dir": self.template_dir,
            "systemd_dir": self.systemd_dir,
            "systemd_template_dir": self.systemd_template_dir,
            "command_runner": self.command_runner,
            "systemctl_available": lambda: True,
            "environ": {},
            "require_root": False,
            "gost_bin": self.gost_bin,
        }
        values.update(overrides)
        return BaseApiInstallGost(**values)

    def test_get_gost_bin_path_uses_explicit_api_path(
        self,
    ) -> None:
        path = get_gost_bin_path(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            template_dir=self.template_dir,
            environ={},
            gost_bin=self.gost_bin,
        )
        info = get_gost_bin_path_info(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            template_dir=self.template_dir,
            environ={},
            gost_bin=self.gost_bin,
        )

        self.assertEqual(path, self.gost_bin)
        self.assertEqual(info["path"], str(self.gost_bin))
        self.assertTrue(info["executable"])
        self.assertEqual(info["source"], "explicit-api")
        json.dumps(info)

    def test_get_gost_bin_path_discovers_from_api_search_path(self) -> None:
        path = self.installer(
            gost_bin=None,
            environ={"PATH": str(self.gost_bin.parent)},
        ).get_gost_bin_path()

        self.assertEqual(path, self.gost_bin)

    def test_legacy_env_files_are_not_read(self) -> None:
        self.config_dir.mkdir()
        (self.config_dir / "server.env").write_text(
            "GOST_BIN=/missing/server-gost\n",
            encoding="utf-8",
        )
        (self.config_dir / "client.env").write_text(
            "GOST_BIN=/missing/client-gost\n",
            encoding="utf-8",
        )

        self.assertEqual(self.installer().get_gost_bin_path(), self.gost_bin)

    def test_non_executable_gost_bin_is_rejected(self) -> None:
        self.gost_bin.chmod(0o644)

        with self.assertRaises(GostBinNotExecutableError):
            self.installer().get_gost_bin_path()

        info = self.installer().get_gost_bin_path_info()
        self.assertFalse(info["executable"])

    def test_install_config_files_preserves_existing_configs(self) -> None:
        self.config_dir.mkdir()
        config = self.config_dir / "config.toml"
        config.write_text(
            'schema_version = 1\n[app]\nrole = "client"\n',
            encoding="utf-8",
        )

        installed, preserved = self.installer().install_config_files()

        self.assertIn('role = "client"', config.read_text(encoding="utf-8"))
        self.assertEqual(preserved, (config,))
        self.assertEqual(
            installed,
            (self.config_dir / "miners.toml",),
        )
        if os.name == "posix":
            self.assertEqual(
                config.stat().st_mode & 0o777,
                0o644,
            )
            self.assertEqual(
                (self.config_dir / "miners.toml").stat().st_mode & 0o777,
                0o644,
            )

    def test_missing_config_is_installed_through_config_update(self) -> None:
        installer = self.installer()

        with mock.patch(
            "gost_thread.base_apis.baseapi_install_gost.update_config",
            return_value=mock.Mock(),
        ) as update_config:
            installed, preserved = installer.install_config_files()

        self.assertEqual(
            installed,
            (
                self.config_dir / "config.toml",
                self.config_dir / "miners.toml",
            ),
        )
        self.assertEqual(preserved, ())
        update_config.assert_called_once_with(
            installer.layout,
            project_config=self.template_dir / "config.example.toml",
            target_config=self.config_dir / "config.toml",
        )

    def test_server_role_installs_units_and_enables_only_server(self) -> None:
        result = self.installer(role=GostRole.SERVER).install()

        self.assertEqual(result.status, GostInstallStatus.INSTALLED)
        self.assertEqual(result.enabled_services, (GOST_SERVER_SERVICE,))
        self.assertEqual(result.disabled_services, ())
        self.assertTrue(result.systemd_manager_reloaded)
        self.assertTrue(
            (self.systemd_dir / "gost-server.service").is_file()
        )
        self.assertTrue(
            (self.systemd_dir / "gost-client.service").is_file()
        )
        self.assertEqual(
            self.commands,
            [
                ("systemctl", "daemon-reload"),
                ("systemctl", "enable", GOST_SERVER_SERVICE),
                ("systemctl", "disable", GOST_CLIENT_SERVICE),
            ],
        )
        json.dumps(result.to_dict())

    def test_missing_systemctl_installs_configuration_only(self) -> None:
        result = self.installer(
            systemctl_available=lambda: False,
        ).install(role=GostRole.CLIENT)

        self.assertEqual(result.status, GostInstallStatus.CONFIG_ONLY)
        self.assertIn("systemctl is not available", result.warning or "")
        self.assertFalse(self.systemd_dir.exists())
        self.assertEqual(self.commands, [])

    def test_no_systemd_installs_configuration_only(self) -> None:
        result = self.installer().install(
            role=GostRole.BOTH,
            no_systemd=True,
        )

        self.assertEqual(result.status, GostInstallStatus.CONFIG_ONLY)
        self.assertEqual(result.role, GostRole.BOTH)
        self.assertFalse(self.systemd_dir.exists())
        self.assertEqual(self.commands, [])

    def test_toml_templates_install_config_catalog_and_python_units(self) -> None:
        source = PROJECT_ROOT / "configs"
        config_text = (source / "config.example.toml").read_text(
            encoding="utf-8"
        )
        (self.template_dir / "config.example.toml").write_text(
            config_text,
            encoding="utf-8",
        )
        shutil.copyfile(
            source / "miners.example.toml",
            self.template_dir / "miners.example.toml",
        )
        for name in (
            "gost-server.toml.service",
            "gost-client.toml.service",
        ):
            shutil.copyfile(
                PROJECT_ROOT / "systemd" / name,
                self.systemd_template_dir / name,
            )

        result = self.installer(role=GostRole.BOTH).install()

        self.assertEqual(result.status, GostInstallStatus.INSTALLED)
        self.assertTrue((self.config_dir / "config.toml").is_file())
        self.assertTrue((self.config_dir / "miners.toml").is_file())
        client_unit = (
            self.systemd_dir / "gost-client.service"
        ).read_text(encoding="utf-8")
        self.assertIn(sys.executable, client_unit)
        self.assertIn("services exec gost-client", client_unit)
        self.assertNotIn("EnvironmentFile=", client_unit)
        if os.name == "posix":
            self.assertEqual(
                (self.config_dir / "config.toml").stat().st_mode & 0o777,
                0o600,
            )
            self.assertEqual(
                (self.config_dir / "miners.toml").stat().st_mode & 0o777,
                0o644,
            )


if __name__ == "__main__":
    unittest.main()
