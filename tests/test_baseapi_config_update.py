"""Tests for configuration path resolution at the base API layer."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest import mock

from gost_thread.base_apis.baseapi_config_update import update_config
from gost_thread.base_utils.paths import AppScope, PathLayout


class BaseApiConfigUpdateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.project_dir = self.root / "project"
        self.config_dir = self.root / "config"
        self.system_config_dir = self.root / "system-config"
        self.systemd_dir = self.root / "systemd"
        self.state_dir = self.root / "state"

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def layout(self, scope: AppScope, config_dir: Path) -> PathLayout:
        return PathLayout(
            scope=scope,
            config_dir=config_dir,
            state_dir=self.state_dir,
            project_dir=self.project_dir,
            systemd_dir=self.systemd_dir,
        )

    def test_user_scope_resolves_project_root_and_user_paths(self) -> None:
        project_config = self.project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        project_config.write_text("schema_version = 1\n", encoding="utf-8")
        user_layout = self.layout(AppScope.USER, self.config_dir)
        root_layout = self.layout(AppScope.SYSTEM, self.system_config_dir)
        result = mock.Mock()

        with mock.patch(
            "gost_thread.base_apis.baseapi_config_update.update_config_files",
            return_value=result,
        ) as update_files:
            selected = update_config(
                user_layout,
                root_layout=root_layout,
                user_layout=user_layout,
            )

        self.assertIs(selected, result)
        update_files.assert_called_once_with(
            project_config=project_config.resolve(),
            root_config=(self.system_config_dir / "config.toml").resolve(),
            user_config=(self.config_dir / "config.toml").resolve(),
            target="user",
            defaults=None,
            migrations=mock.ANY,
            target_version=None,
            mutation=None,
            backup_dir=(self.state_dir / "backups").resolve(),
            copy_file=None,
            create_if_missing=False,
            dry_run=False,
        )

    def test_system_target_selects_root_config(self) -> None:
        user_layout = self.layout(AppScope.USER, self.config_dir)
        system_layout = self.layout(
            AppScope.SYSTEM,
            self.system_config_dir,
        )
        result = mock.Mock()

        with mock.patch(
            "gost_thread.base_apis.baseapi_config_update.update_config_files",
            return_value=result,
        ) as update_files:
            update_config(
                user_layout,
                target_layout=system_layout,
                root_layout=system_layout,
                user_layout=user_layout,
            )

        self.assertEqual(
            update_files.call_args.kwargs["target"],
            "root",
        )
        self.assertEqual(
            update_files.call_args.kwargs["root_config"],
            (self.system_config_dir / "config.toml").resolve(),
        )


if __name__ == "__main__":
    unittest.main()
