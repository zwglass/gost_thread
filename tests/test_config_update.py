"""Tests for versioned user configuration updates."""

from __future__ import annotations

import os
import tempfile
import tomllib
import unittest
from pathlib import Path

import tomli_w

from gost_thread.config.model import migrate_app_document_v1_to_v2
from gost_thread.base_utils.config_store import (
    ConfigFileNotFoundError,
    ConfigParseError,
    ConfigStore,
)
from gost_thread.base_utils.config_update import (
    ConfigMigrationError,
    ConfigUpdater,
    InvalidConfigVersionError,
    MigrationStep,
    MissingMigrationError,
    NewerConfigVersionError,
    UpdateStatus,
    migrate_user_config,
    update,
)


class ConfigUpdaterTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.config_file = self.root / "config/config.toml"
        self.backup_dir = self.root / "state/backups"
        self.store = ConfigStore(
            config_file=self.config_file,
            backup_dir=self.backup_dir,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def write_config(self, document: dict[str, object]) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )

    def read_config(self) -> dict[str, object]:
        import tomllib

        return tomllib.loads(self.config_file.read_text(encoding="utf-8"))

    def test_creates_missing_config_with_defaults(self) -> None:
        updater = ConfigUpdater(
            self.store,
            {
                "schema_version": 1,
                "app": {"role": "client"},
                "miners": {"update": {"restart_active": True}},
            },
        )

        result = updater.update()

        self.assertEqual(result.status, UpdateStatus.CREATED)
        self.assertTrue(result.config_file.is_file())
        self.assertEqual(self.read_config(), result.document)
        if os.name == "posix":
            self.assertEqual(result.config_file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(result.backup_file, None)

    def test_adds_new_defaults_and_preserves_user_values(self) -> None:
        self.write_config(
            {
                "schema_version": 1,
                "app": {"role": "server", "worker": "rig-01"},
                "profiles": {"luckypool": {"target_port": 3360}},
                "custom": {"keep": True},
            }
        )
        updater = ConfigUpdater(
            self.store,
            {
                "schema_version": 1,
                "app": {"role": "client", "theme": "dark"},
                "network": {"timeout_seconds": 30},
                "profiles": {
                    "luckypool": {
                        "target_port": 3333,
                        "default_miner": "srbminer",
                    }
                },
            },
        )

        result = updater.update()
        config = self.read_config()

        self.assertEqual(result.status, UpdateStatus.UPDATED)
        self.assertEqual(config["app"]["role"], "server")
        self.assertEqual(config["app"]["worker"], "rig-01")
        self.assertEqual(config["app"]["theme"], "dark")
        self.assertEqual(config["profiles"]["luckypool"]["target_port"], 3360)
        self.assertEqual(
            config["profiles"]["luckypool"]["default_miner"],
            "srbminer",
        )
        self.assertEqual(config["custom"], {"keep": True})
        self.assertIn("app.theme", result.added_paths)
        self.assertIn("network.timeout_seconds", result.added_paths)
        self.assertIsNotNone(result.backup_file)
        self.assertEqual(
            result.backup_file.read_text(encoding="utf-8"),
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "app": {"role": "server", "worker": "rig-01"},
                    "profiles": {"luckypool": {"target_port": 3360}},
                    "custom": {"keep": True},
                }
            ),
        )

    def test_runs_versioned_migration_chain(self) -> None:
        self.write_config(
            {
                "schema_version": 1,
                "old": {"miner": "srbminer", "keep": "value"},
            }
        )

        def migrate_1_to_2(document: dict[str, object]) -> dict[str, object]:
            old = document.pop("old")
            document["mining"] = {"miner": old["miner"]}
            document["notice"] = old["keep"]
            return document

        def migrate_2_to_3(document: dict[str, object]) -> dict[str, object]:
            document["mining"]["workers"] = ["default"]
            return document

        updater = ConfigUpdater(
            self.store,
            {
                "schema_version": 3,
                "mining": {"restart_active": True},
            },
            target_version=3,
            migrations={
                1: MigrationStep(migrate_1_to_2, "rename old mining table"),
                2: migrate_2_to_3,
            },
        )

        result = updater.update()
        config = self.read_config()

        self.assertEqual(result.status, UpdateStatus.MIGRATED)
        self.assertEqual(result.previous_version, 1)
        self.assertEqual(result.current_version, 3)
        self.assertEqual(config["schema_version"], 3)
        self.assertEqual(config["mining"]["miner"], "srbminer")
        self.assertEqual(config["mining"]["workers"], ["default"])
        self.assertTrue(config["mining"]["restart_active"])
        self.assertEqual(config["notice"], "value")
        self.assertEqual(
            result.applied_migrations,
            (
                "rename old mining table",
                "schema 2 to 3",
            ),
        )

    def test_missing_migration_does_not_change_file(self) -> None:
        original = {"schema_version": 1, "app": {"role": "client"}}
        self.write_config(original)
        before = self.config_file.read_bytes()
        updater = ConfigUpdater(
            self.store,
            {"schema_version": 2, "app": {"role": "client"}},
            target_version=2,
        )

        with self.assertRaises(MissingMigrationError):
            updater.update()

        self.assertEqual(self.config_file.read_bytes(), before)
        self.assertFalse(self.backup_dir.exists())

    def test_refuses_newer_config_without_changing_file(self) -> None:
        original = {"schema_version": 3, "app": {"role": "client"}}
        self.write_config(original)
        before = self.config_file.read_bytes()
        updater = ConfigUpdater(
            self.store,
            {"schema_version": 1},
            target_version=1,
        )

        with self.assertRaises(NewerConfigVersionError):
            updater.update()

        self.assertEqual(self.config_file.read_bytes(), before)

    def test_dry_run_returns_preview_without_writing(self) -> None:
        original = {"schema_version": 1, "app": {"role": "client"}}
        self.write_config(original)
        before = self.config_file.read_bytes()

        result = migrate_user_config(
            self.store,
            {
                "schema_version": 2,
                "app": {"role": "client", "theme": "dark"},
            },
            target_version=2,
            migrations={1: lambda document: document},
            dry_run=True,
        )

        self.assertEqual(result.status, UpdateStatus.MIGRATED)
        self.assertTrue(result.dry_run)
        self.assertEqual(result.document["app"]["theme"], "dark")
        self.assertIsNone(result.backup_file)
        self.assertEqual(self.config_file.read_bytes(), before)
        self.assertFalse(self.backup_dir.exists())

    def test_second_update_is_unchanged(self) -> None:
        updater = ConfigUpdater(
            self.store,
            {"schema_version": 1, "app": {"role": "client"}},
        )

        first = updater.update()
        second = updater.update()

        self.assertEqual(first.status, UpdateStatus.CREATED)
        self.assertEqual(second.status, UpdateStatus.UNCHANGED)
        self.assertFalse(second.changed)
        self.assertIsNone(second.backup_file)

    def test_missing_config_can_be_rejected(self) -> None:
        updater = ConfigUpdater(self.store, {"schema_version": 1})
        with self.assertRaises(ConfigFileNotFoundError):
            updater.update(create_if_missing=False)

    def test_invalid_toml_is_reported_without_writing(self) -> None:
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text("[broken\n", encoding="utf-8")
        updater = ConfigUpdater(self.store, {"schema_version": 1})

        with self.assertRaises(ConfigParseError):
            updater.update()

        self.assertEqual(
            self.config_file.read_text(encoding="utf-8"),
            "[broken\n",
        )

    def test_invalid_version_is_rejected(self) -> None:
        for invalid_version in ("1", True, 0, -1):
            with self.subTest(version=invalid_version):
                self.write_config(
                    {
                        "schema_version": invalid_version,
                        "app": {"role": "client"},
                    }
                )
                updater = ConfigUpdater(self.store, {"schema_version": 1})
                with self.assertRaises(InvalidConfigVersionError):
                    updater.update()

    def test_failed_migration_preserves_original_file(self) -> None:
        original = {"schema_version": 1, "app": {"role": "client"}}
        self.write_config(original)
        before = self.config_file.read_bytes()

        def fail(_: dict[str, object]) -> dict[str, object]:
            raise RuntimeError("migration bug")

        updater = ConfigUpdater(
            self.store,
            {"schema_version": 2},
            target_version=2,
            migrations={1: fail},
        )

        with self.assertRaises(ConfigMigrationError):
            updater.update()

        self.assertEqual(self.config_file.read_bytes(), before)

    def test_invalid_default_value_is_rejected_before_writing(self) -> None:
        with self.assertRaisesRegex(RuntimeError, "unsupported TOML value"):
            ConfigUpdater(
                self.store,
                {"schema_version": 1, "invalid": None},
            )
        self.assertFalse(self.config_file.exists())

    def test_default_schema_version_must_match_target(self) -> None:
        with self.assertRaises(InvalidConfigVersionError):
            ConfigUpdater(
                self.store,
                {"schema_version": 1},
                target_version=2,
            )

    def test_summary_does_not_include_config_values(self) -> None:
        updater = ConfigUpdater(
            self.store,
            {
                "schema_version": 1,
                "gost": {"password": "secret"},
            },
        )
        result = updater.update()
        summary = result.summary()

        self.assertNotIn("secret", repr(summary))
        self.assertEqual(summary["status"], "created")

    def test_updates_project_config_then_copies_runtime_config(self) -> None:
        project_dir = self.root / "project"
        project_config = project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        project_config.write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "app": {"worker_name": "project-source"},
                    "api": {"role": "gateway"},
                }
            ),
            encoding="utf-8",
        )
        project_config.chmod(0o640)
        runtime_config = self.root / "runtime/config.toml"
        runtime_config.parent.mkdir()
        runtime_config.write_text('schema_version = 1\n', encoding="utf-8")
        root_config = self.root / "root/config.toml"
        root_config.parent.mkdir()
        root_config.write_text(
            'schema_version = 1\n[app]\nrole = "server"\n',
            encoding="utf-8",
        )

        result = update(
            project_config=project_config,
            root_config=root_config,
            user_config=runtime_config,
            target="user",
            target_version=1,
            mutation=lambda document: {
                **document,
                "api": {
                    **document["api"],
                    "enrollment_code": "shared-" + "x" * 32,
                },
            },
        )

        self.assertIsNotNone(result)
        self.assertEqual(result.status, UpdateStatus.UPDATED)
        self.assertEqual(
            tomllib.loads(runtime_config.read_text(encoding="utf-8"))["api"][
                "role"
            ],
            "gateway",
        )
        self.assertEqual(
            tomllib.loads(project_config.read_text(encoding="utf-8"))["api"][
                "enrollment_code"
            ],
            "shared-" + "x" * 32,
        )
        self.assertEqual(
            runtime_config.read_bytes(),
            project_config.read_bytes(),
        )
        self.assertEqual(project_config.stat().st_mode & 0o777, 0o640)
        self.assertEqual(runtime_config.stat().st_mode & 0o777, 0o600)

    def test_v1_api_role_fields_migrate_to_v2_sections(self) -> None:
        self.write_config(
            {
                "schema_version": 1,
                "api": {
                    "host": "0.0.0.0",
                    "port": 8766,
                    "role": "gateway",
                    "ssl_certfile": "tls/server.crt",
                    "ssl_keyfile": "tls/server.key",
                    "oidc": {"issuer": "https://id.example"},
                    "gateway": {
                        "url": "https://gateway.example:8766",
                        "enrollment_code": "shared-" + "x" * 32,
                        "signing_key": "s" * 32,
                        "allowed_node_hosts": ["127.0.0.1"],
                    },
                },
            }
        )
        updater = ConfigUpdater(
            self.store,
            {"schema_version": 2},
            migrations={
                1: MigrationStep(migrate_app_document_v1_to_v2),
            },
        )

        result = updater.update()

        self.assertEqual(result.previous_version, 1)
        self.assertEqual(result.current_version, 2)
        api = result.document["api"]
        self.assertNotIn("role", api)
        self.assertTrue(api["gateway"]["enabled"])
        self.assertEqual(
            api["gateway"]["public_url"],
            "https://gateway.example:8766",
        )
        self.assertEqual(
            api["enrollment"]["code"],
            "shared-" + "x" * 32,
        )
        self.assertNotIn("enrollment_code", api["gateway"])

    def test_update_uses_runtime_config_when_project_source_is_missing(
        self,
    ) -> None:
        runtime_config = self.root / "runtime/config.toml"
        runtime_config.parent.mkdir()
        runtime_config.write_text(
            'schema_version = 1\n[app]\nrole = "client"\n',
            encoding="utf-8",
        )
        root_config = self.root / "root/config.toml"

        result = update(
            project_config=self.root / "project/configs/config.toml",
            root_config=root_config,
            user_config=runtime_config,
            target="user",
            target_version=1,
            mutation=lambda document: {
                **document,
                "app": {"role": "server"},
            },
        )

        self.assertIsNotNone(result)
        self.assertEqual(
            tomllib.loads(runtime_config.read_text(encoding="utf-8"))["app"][
                "role"
            ],
            "server",
        )

    def test_update_can_delegate_runtime_copy(self) -> None:
        project_dir = self.root / "project"
        project_config = project_dir / "configs/config.toml"
        project_config.parent.mkdir(parents=True)
        project_config.write_text(
            'schema_version = 1\n[app]\nrole = "gateway"\n',
            encoding="utf-8",
        )
        runtime_config = self.root / "runtime/config.toml"
        root_config = self.root / "root/config.toml"
        copies: list[tuple[Path, Path]] = []

        update(
            project_config=project_config,
            root_config=root_config,
            user_config=runtime_config,
            target="user",
            target_version=1,
            copy_file=lambda source, destination: copies.append(
                (source, destination)
            ),
        )

        self.assertEqual(copies, [(project_config, runtime_config)])
        self.assertFalse(runtime_config.exists())


if __name__ == "__main__":
    unittest.main()
