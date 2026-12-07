"""Tests for the native GOST configuration installer API."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any, Sequence

from gost_thread.base_apis.baseapi_install_gost import (
    BaseApiInstallGost,
    GostBinConfigError,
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

        for name in ("server.env", "client.env", "profiles.env"):
            (self.template_dir / name).write_text(
                f"GOST_BIN='{self.gost_bin}'\n",
                encoding="utf-8",
            )
        for name in ("gost-server.service", "gost-client.service"):
            (self.systemd_template_dir / name).write_text(
                f"[Service]\n# {name}\n",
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
        }
        values.update(overrides)
        return BaseApiInstallGost(**values)

    def test_get_gost_bin_path_uses_installed_configs_and_normalizes_quotes(
        self,
    ) -> None:
        self.config_dir.mkdir()
        (self.config_dir / "server.env").write_text(
            f"GOST_BIN=\"'{self.gost_bin}'\"\n",
            encoding="utf-8",
        )
        (self.config_dir / "client.env").write_text(
            f"GOST_BIN='{self.gost_bin}'\n",
            encoding="utf-8",
        )

        path = get_gost_bin_path(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            template_dir=self.template_dir,
            environ={},
        )
        info = get_gost_bin_path_info(
            config_dir=self.config_dir,
            project_dir=self.project_dir,
            template_dir=self.template_dir,
            environ={},
        )

        self.assertEqual(path, self.gost_bin)
        self.assertEqual(info["path"], str(self.gost_bin))
        self.assertTrue(info["executable"])
        self.assertTrue(info["consistent"])
        self.assertEqual(
            info["server_config_file"],
            str(self.config_dir / "server.env"),
        )
        json.dumps(info)

    def test_get_gost_bin_path_falls_back_to_project_templates(self) -> None:
        path = self.installer().get_gost_bin_path()

        self.assertEqual(path, self.gost_bin)
        self.assertEqual(
            self.installer().effective_config_file("server.env"),
            self.template_dir / "server.env",
        )

    def test_mismatched_gost_bin_paths_are_rejected(self) -> None:
        self.config_dir.mkdir()
        (self.config_dir / "server.env").write_text(
            f"GOST_BIN={self.gost_bin}\n",
            encoding="utf-8",
        )
        (self.config_dir / "client.env").write_text(
            "GOST_BIN=/opt/another/gost\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(GostBinConfigError, "must be the same"):
            self.installer().get_gost_bin_path()

    def test_non_executable_gost_bin_is_rejected(self) -> None:
        self.gost_bin.chmod(0o644)

        with self.assertRaises(GostBinNotExecutableError):
            self.installer().get_gost_bin_path()

        info = self.installer().get_gost_bin_path_info()
        self.assertFalse(info["executable"])

    def test_install_config_files_preserves_existing_configs(self) -> None:
        self.config_dir.mkdir()
        server = self.config_dir / "server.env"
        server.write_text("GOST_BIN='/custom/gost'\n", encoding="utf-8")

        installed, preserved = self.installer().install_config_files()

        self.assertEqual(
            server.read_text(encoding="utf-8"),
            "GOST_BIN='/custom/gost'\n",
        )
        self.assertEqual(preserved, (server,))
        self.assertEqual(
            installed,
            (
                self.config_dir / "client.env",
                self.config_dir / "profiles.env",
            ),
        )
        if os.name == "posix":
            self.assertEqual(server.stat().st_mode & 0o777, 0o644)
            self.assertEqual(
                (self.config_dir / "client.env").stat().st_mode & 0o777,
                0o644,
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


if __name__ == "__main__":
    unittest.main()
