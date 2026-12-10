"""Tests for configured shared gateway enrollment keys."""

from __future__ import annotations

import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

import tomli_w

from gost_thread.base_apis.baseapi_gateway_bootstrap import (
    ensure_gateway_enrollment_code,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class GatewayBootstrapTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_file = self.root / "config.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.config_file,
        )
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"]["role"] = "gateway"
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_empty_key_is_generated_and_persisted(self) -> None:
        code, generated = ensure_gateway_enrollment_code(
            config_file=self.config_file,
            backup_dir=self.root / "backups",
            generate=lambda _size: "shared-" + "x" * 32,
        )

        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        self.assertTrue(generated)
        self.assertEqual(code, "shared-" + "x" * 32)
        self.assertEqual(
            document["api"]["gateway"]["enrollment_code"],
            code,
        )
        self.assertEqual(
            self.config_file.stat().st_mode & 0o777,
            0o600,
        )
        self.assertEqual(len(list((self.root / "backups").iterdir())), 1)

    def test_existing_key_is_never_replaced(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"]["gateway"]["enrollment_code"] = "existing-" + "y" * 32
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )
        before = self.config_file.read_bytes()

        code, generated = ensure_gateway_enrollment_code(
            config_file=self.config_file,
            backup_dir=self.root / "backups",
            generate=lambda _size: "replacement-" + "z" * 32,
        )

        self.assertFalse(generated)
        self.assertEqual(code, "existing-" + "y" * 32)
        self.assertEqual(self.config_file.read_bytes(), before)
        self.assertFalse((self.root / "backups").exists())


if __name__ == "__main__":
    unittest.main()
