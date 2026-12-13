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
from gost_thread.config import ConfigValidationError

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

    def test_empty_key_is_generated_in_document(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))

        updated = ensure_gateway_enrollment_code(
            document,
            generate=lambda _size: "shared-" + "x" * 32,
        )

        self.assertEqual(
            updated["api"]["gateway"]["enrollment_code"],
            "shared-" + "x" * 32,
        )

    def test_existing_key_is_never_replaced(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"]["gateway"]["enrollment_code"] = "existing-" + "y" * 32

        updated = ensure_gateway_enrollment_code(
            document,
            generate=lambda _size: "replacement-" + "z" * 32,
        )

        self.assertEqual(
            updated["api"]["gateway"]["enrollment_code"],
            "existing-" + "y" * 32,
        )

    def test_non_gateway_document_is_rejected(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"]["role"] = "standalone"

        with self.assertRaisesRegex(ConfigValidationError, "role=gateway"):
            ensure_gateway_enrollment_code(document)


if __name__ == "__main__":
    unittest.main()
