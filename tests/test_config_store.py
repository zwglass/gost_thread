"""Tests for explicitly located TOML configuration storage."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from gost_thread.base_utils.config_store import (
    ConfigFileNotFoundError,
    ConfigParseError,
    ConfigStore,
)


class ConfigStoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.config_file = self.root / "custom/config.toml"
        self.backup_dir = self.root / "custom-state/backups"
        self.store = ConfigStore(
            config_file=self.config_file,
            backup_dir=self.backup_dir,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_uses_explicitly_injected_paths(self) -> None:
        self.assertEqual(self.store.config_file, self.config_file)
        self.assertEqual(self.store.backup_dir, self.backup_dir)

    def test_reads_and_atomically_writes_configuration(self) -> None:
        document = {
            "schema_version": 1,
            "profiles": {"luckypool": {"miners": ["srbminer"]}},
        }

        self.store.write(document)

        self.assertTrue(self.config_file.is_file())
        self.assertEqual(self.store.read(), document)
        if os.name == "posix":
            self.assertEqual(
                self.config_file.stat().st_mode & 0o777,
                0o600,
            )

    def test_backup_uses_injected_backup_directory(self) -> None:
        self.store.write({"schema_version": 1, "app": {"role": "client"}})
        original = self.config_file.read_bytes()

        backup = self.store.backup()

        self.assertEqual(backup.parent, self.backup_dir)
        self.assertEqual(backup.read_bytes(), original)
        if os.name == "posix":
            self.assertEqual(backup.stat().st_mode & 0o777, 0o600)

    def test_explicit_file_mode_is_used_for_non_secret_catalog(self) -> None:
        store = ConfigStore(
            config_file=self.root / "catalog/miners.toml",
            backup_dir=self.backup_dir,
            file_mode=0o644,
        )
        store.write({"schema_version": 1, "miners": []})

        if os.name == "posix":
            self.assertEqual(store.config_file.stat().st_mode & 0o777, 0o644)

    def test_missing_file_raises_store_error(self) -> None:
        with self.assertRaises(ConfigFileNotFoundError):
            self.store.read()

    def test_invalid_toml_raises_store_error(self) -> None:
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text("[broken\n", encoding="utf-8")

        with self.assertRaises(ConfigParseError):
            self.store.read()


if __name__ == "__main__":
    unittest.main()
