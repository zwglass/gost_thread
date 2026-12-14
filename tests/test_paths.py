"""Tests for the centralized platformdirs-backed path layout."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from platformdirs import PlatformDirs

from gost_thread.base_utils.paths import (
    AppScope,
    DEPLOYMENT_CONFIG_DIR,
    DirectoryKind,
    FileKind,
    InvalidPathError,
    PathLayout,
    PathLayoutError,
    PathOutsideRootError,
    SYSTEM_CACHE_DIR,
    SYSTEM_DATA_DIR,
    SYSTEM_LOG_DIR,
    SYSTEM_RUNTIME_DIR,
    SYSTEM_SYSTEMD_DIR,
    deployment_config_dir,
)


class PathLayoutTests(unittest.TestCase):
    def test_user_scope_uses_platformdirs(self) -> None:
        layout = PathLayout(scope=AppScope.USER)
        expected = PlatformDirs(
            "gost-thread",
            appauthor=False,
            multipath=False,
            opinion=True,
        )

        self.assertEqual(layout.config_dir, Path(expected.user_config_dir))
        self.assertEqual(layout.data_dir, Path(expected.user_data_dir))
        self.assertEqual(layout.cache_dir, Path(expected.user_cache_dir))
        self.assertEqual(layout.state_dir, Path(expected.user_state_dir))
        self.assertEqual(layout.log_dir, Path(expected.user_log_dir))
        self.assertEqual(layout.runtime_dir, Path(expected.user_runtime_dir))
        self.assertEqual(layout.miners_dir, Path(expected.user_data_dir) / "miners")
        self.assertEqual(
            layout.runtime_state_file,
            Path(expected.user_config_dir) / "runtime.toml",
        )
        self.assertEqual(
            layout.gateway_db,
            Path(expected.user_state_dir) / "gateway.sqlite3",
        )
        self.assertEqual(
            layout.node_auth_file,
            Path(expected.user_config_dir) / "node-auth.toml",
        )

    def test_system_scope_uses_central_system_directories(self) -> None:
        layout = PathLayout(scope=AppScope.SYSTEM)

        self.assertEqual(
            layout.config_dir,
            DEPLOYMENT_CONFIG_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.data_dir,
            SYSTEM_DATA_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.cache_dir,
            SYSTEM_CACHE_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.state_dir,
            SYSTEM_DATA_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.log_dir,
            SYSTEM_LOG_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.runtime_dir,
            SYSTEM_RUNTIME_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.systemd_dir,
            SYSTEM_SYSTEMD_DIR.resolve(strict=False),
        )
        self.assertEqual(
            layout.runtime_state_file,
            DEPLOYMENT_CONFIG_DIR.resolve(strict=False) / "runtime.toml",
        )

    def test_current_layout_selects_scope_from_effective_user(self) -> None:
        self.assertEqual(
            PathLayout.current(environ={}, euid=0).scope,
            AppScope.SYSTEM,
        )
        self.assertEqual(
            PathLayout.current(environ={}, euid=1000).scope,
            AppScope.USER,
        )

    def test_managed_files_and_subdirectories_are_derived(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            layout = PathLayout(
                config_dir=root / "config",
                data_dir=root / "data",
                cache_dir=root / "cache",
                state_dir=root / "state",
                log_dir=root / "log",
                runtime_dir=root / "run",
            )

            self.assertEqual(layout.file(FileKind.CONFIG), root / "config/config.toml")
            self.assertEqual(
                layout.file("miners_catalog"),
                root / "config/miners.toml",
            )
            self.assertEqual(
                layout.file(FileKind.RUNTIME_STATE),
                root / "config/runtime.toml",
            )
            self.assertEqual(
                layout.file(FileKind.GATEWAY_DB),
                root / "state/gateway.sqlite3",
            )
            self.assertEqual(
                layout.file(FileKind.NODE_AUTH),
                root / "config/node-auth.toml",
            )
            self.assertEqual(
                layout.directory(DirectoryKind.DOWNLOADS),
                root / "cache/miners/downloads",
            )
            self.assertEqual(
                layout.directory(DirectoryKind.ARTIFACTS),
                root / "cache/miners/artifacts",
            )
            self.assertEqual(
                layout.directory(DirectoryKind.LOCKS),
                root / "state/locks",
            )

    def test_environment_overrides_are_absolute_and_legacy_compatible(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            environ = {
                "GOST_THREAD_SCOPE": "system",
                "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                "GOST_THREAD_DATA_DIR": str(root / "data"),
                "GOST_THREAD_CACHE_DIR": str(root / "cache"),
                "GOST_THREAD_STATE_DIR": str(root / "state"),
                "GOST_THREAD_LOG_DIR": str(root / "log"),
                "GOST_THREAD_RUNTIME_DIR": str(root / "run"),
                "PEARL_MINERS_DIR": str(root / "legacy-miners"),
                "GOST_THREAD_CONFIG_FILE": str(root / "custom/config.toml"),
                "GOST_THREAD_GATEWAY_DB": str(root / "custom/gateway.sqlite3"),
                "GOST_THREAD_NODE_AUTH_FILE": str(root / "custom/node-auth.toml"),
            }

            layout = PathLayout.from_environment(environ=environ)

            self.assertEqual(layout.scope, AppScope.SYSTEM)
            self.assertEqual(layout.config_dir, root / "config")
            self.assertEqual(layout.miners_dir, root / "legacy-miners")
            self.assertEqual(layout.config_file, root / "custom/config.toml")
            self.assertEqual(
                layout.runtime_state_file,
                root / "config/runtime.toml",
            )
            self.assertEqual(
                layout.gateway_db,
                root / "custom/gateway.sqlite3",
            )
            self.assertEqual(
                layout.node_auth_file,
                root / "custom/node-auth.toml",
            )

    def test_explicit_config_file_uses_its_own_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = PathLayout.from_environment(
                environ={
                    "GOST_THREAD_SCOPE": "user",
                    "GOST_THREAD_CONFIG_DIR": str(root / "default"),
                }
            )
            explicit = root / "gateway/gateway.toml"

            selected = base.with_config_file(explicit)

            self.assertEqual(selected.config_file, explicit)
            self.assertEqual(selected.config_dir, explicit.parent)
            self.assertEqual(
                selected.node_auth_file,
                explicit.parent / "node-auth.toml",
            )
            self.assertEqual(
                selected.runtime_state_file,
                explicit.parent / "runtime.toml",
            )

    def test_new_miner_override_wins_over_legacy_variable(self) -> None:
        with (
            tempfile.TemporaryDirectory() as first,
            tempfile.TemporaryDirectory() as second,
        ):
            layout = PathLayout.from_environment(
                environ={
                    "GOST_THREAD_MINERS_DIR": first,
                    "PEARL_MINERS_DIR": second,
                }
            )

            self.assertEqual(layout.miners_dir, Path(first).resolve())

    def test_empty_or_relative_environment_path_is_rejected(self) -> None:
        with self.assertRaises(InvalidPathError):
            PathLayout.from_environment(environ={"GOST_THREAD_CONFIG_DIR": ""})
        with self.assertRaises(InvalidPathError):
            PathLayout.from_environment(environ={"GOST_THREAD_DATA_DIR": "relative"})

    def test_filesystem_root_is_rejected(self) -> None:
        with self.assertRaises(InvalidPathError):
            PathLayout(config_dir=Path("/"))

    def test_safe_join_rejects_parent_and_absolute_paths(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            with self.assertRaises(PathOutsideRootError):
                PathLayout.safe_join(root, "..")
            with self.assertRaises(PathOutsideRootError):
                PathLayout.safe_join(root, "/tmp")

    @unittest.skipUnless(hasattr(os, "symlink"), "symlinks are unavailable")
    def test_safe_join_rejects_symlink_escape(self) -> None:
        with (
            tempfile.TemporaryDirectory() as tmp,
            tempfile.TemporaryDirectory() as outside,
        ):
            root = Path(tmp).resolve()
            (root / "escape").symlink_to(
                Path(outside).resolve(),
                target_is_directory=True,
            )
            with self.assertRaises(PathOutsideRootError):
                PathLayout.safe_join(root, "escape", "file.txt")

    def test_miner_paths_are_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            layout = PathLayout(miners_dir=Path(tmp) / "miners")

            self.assertEqual(
                layout.miner_workdir("onezerominer"),
                Path(tmp).resolve() / "miners/onezerominer",
            )
            self.assertEqual(
                layout.miner_binary("onezerominer", "onezerominer"),
                Path(tmp).resolve() / "miners/onezerominer/onezerominer",
            )
            self.assertEqual(
                layout.miner_download_dir("onezerominer"),
                layout.downloads_dir / "onezerominer",
            )
            digest = "a" * 64
            self.assertEqual(
                layout.miner_artifact_dir("onezerominer", digest),
                layout.artifacts_dir / "onezerominer" / "aa" / digest,
            )
            with self.assertRaises(PathLayoutError):
                layout.miner_workdir("../escape")
            with self.assertRaises(PathLayoutError):
                layout.miner_binary("onezerominer", "../binary")
            with self.assertRaises(PathLayoutError):
                layout.miner_artifact_dir("onezerominer", "../escape")

    def test_ensure_directories_creates_the_managed_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            layout = PathLayout(
                config_dir=root / "config",
                data_dir=root / "data",
                cache_dir=root / "cache",
                state_dir=root / "state",
                log_dir=root / "log",
                runtime_dir=root / "run",
            )

            layout.ensure_directories(mode=0o750)

            for kind in DirectoryKind:
                path = layout.directory(kind)
                self.assertTrue(path.is_dir(), path)
                if os.name == "posix":
                    self.assertEqual(path.stat().st_mode & 0o777, 0o750)

    def test_invalid_scope_and_named_path_are_rejected(self) -> None:
        with self.assertRaises(PathLayoutError):
            PathLayout(scope="world")
        layout = PathLayout()
        with self.assertRaises(PathLayoutError):
            layout.directory("unknown")
        with self.assertRaises(PathLayoutError):
            layout.file("unknown")

    def test_from_environment_uses_given_mapping_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.dict(
                os.environ,
                {
                    "GOST_THREAD_CONFIG_DIR": "/should/not/be/read",
                    "GOST_THREAD_SCOPE": "system",
                },
            ):
                layout = PathLayout.from_environment(
                    environ={"GOST_THREAD_CONFIG_DIR": tmp}
                )

            self.assertEqual(layout.scope, AppScope.USER)
            self.assertEqual(layout.config_dir, Path(tmp).resolve())

    def test_system_layout_ignores_user_path_overrides(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "GOST_THREAD_CONFIG_DIR": "/should/not/be/read",
                "GOST_THREAD_SCOPE": "user",
            },
        ):
            layout = PathLayout.system()

        self.assertEqual(layout.scope, AppScope.SYSTEM)
        self.assertEqual(
            layout.config_dir,
            deployment_config_dir(environ={}),
        )

    def test_deployment_config_dir_has_automatic_defaults_and_overrides(
        self,
    ) -> None:
        self.assertEqual(
            deployment_config_dir(environ={}),
            Path("/etc/gost-thread").resolve(strict=False),
        )
        with (
            tempfile.TemporaryDirectory() as first,
            tempfile.TemporaryDirectory() as second,
        ):
            environment = {"GOST_THREAD_CONFIG_DIR": first}
            self.assertEqual(
                deployment_config_dir(environ=environment),
                Path(first).resolve(),
            )
            self.assertEqual(
                deployment_config_dir(second, environ=environment),
                Path(second).resolve(),
            )

    def test_as_dict_contains_all_named_paths(self) -> None:
        values = PathLayout().as_dict()
        self.assertEqual(len(values), len(DirectoryKind) + len(FileKind))
        self.assertIn("directory.config", values)
        self.assertIn("file.miners_catalog", values)
        self.assertIn("file.gateway_db", values)
        self.assertIn("file.node_auth", values)


if __name__ == "__main__":
    unittest.main()
