"""Tests for the Python miner installer API."""

from __future__ import annotations

import hashlib
import io
import json
import os
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gost_thread.base_apis.baseapi_install_miners import (
    BaseApiInstallMiners,
    MinerDigestError,
    MinerInstallStatus,
    MinerNotInstalledError,
    get_miner_path,
    get_miner_path_info,
)
from gost_thread.base_utils.paths import PathLayout


class FakeResponse(io.BytesIO):
    def __enter__(self) -> FakeResponse:
        return self

    def __exit__(self, *_args: object) -> None:
        self.close()


def tar_gz(member_name: str, payload: bytes) -> bytes:
    output = io.BytesIO()
    info = tarfile.TarInfo(member_name)
    info.size = len(payload)
    info.mode = 0o755
    with tarfile.open(fileobj=output, mode="w:gz") as archive:
        archive.addfile(info, io.BytesIO(payload))
    return output.getvalue()


class BaseApiInstallMinersTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.data_dir = self.root / "user-data"
        self.layout = PathLayout(
            config_dir=self.root / "config",
            data_dir=self.data_dir,
            cache_dir=self.root / "cache",
            state_dir=self.root / "state",
            log_dir=self.root / "log",
            runtime_dir=self.root / "run",
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_installs_fixed_binary_below_user_data_miners(self) -> None:
        payload = b"#!/bin/sh\necho alpha\n"

        def opener(_request: Any, *, timeout: float) -> FakeResponse:
            self.assertGreater(timeout, 0)
            return FakeResponse(payload)

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
        )

        result = installer.install_miner("alpha-miner")

        expected = self.data_dir / "miners/alpha-miner/alpha-miner"
        self.assertEqual(result.status, MinerInstallStatus.INSTALLED)
        self.assertEqual(result.path, expected)
        self.assertEqual(expected.read_bytes(), payload)
        if os.name == "posix":
            self.assertTrue(os.access(expected, os.X_OK))
        self.assertEqual(
            (expected.parent / ".gost-thread-release.env").is_file(),
            True,
        )
        self.assertEqual(installer.get_miner_path("alpha-miner"), expected)

    def test_existing_github_miner_is_unchanged_without_update(self) -> None:
        expected = self.layout.miner_binary("srbminer", "SRBMiner-MULTI")
        expected.parent.mkdir(parents=True)
        expected.write_text("#!/bin/sh\n", encoding="utf-8")
        expected.chmod(0o755)

        def unexpected_opener(*_args: object, **_kwargs: object) -> Any:
            raise AssertionError("network must not be used for an installed miner")

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=unexpected_opener,
        )
        result = installer.install_miner("srbminer")

        self.assertEqual(result.status, MinerInstallStatus.UNCHANGED)
        self.assertEqual(result.path, expected)

    def test_installs_and_updates_github_archive_atomically(self) -> None:
        archive = tar_gz(
            "srbminer/SRBMiner-MULTI",
            b"#!/bin/sh\necho srbminer\n",
        )
        digest = hashlib.sha256(archive).hexdigest()
        release = {
            "tag_name": "v1.2.3",
            "assets": [
                {
                    "name": "SRBMiner-Multi-1-2-3-Linux.tar.gz",
                    "browser_download_url": "https://example.test/srbminer.tar.gz",
                    "digest": f"sha256:{digest}",
                }
            ],
        }
        calls: list[str] = []

        def opener(request: Any, *, timeout: float) -> FakeResponse:
            self.assertGreater(timeout, 0)
            calls.append(request.full_url)
            if request.full_url.endswith("/releases/latest"):
                return FakeResponse(json.dumps(release).encode())
            return FakeResponse(archive)

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
        )

        installed = installer.install_miner("srbminer")
        expected = self.data_dir / "miners/srbminer/SRBMiner-MULTI"

        self.assertEqual(installed.status, MinerInstallStatus.INSTALLED)
        self.assertEqual(installed.version, "v1.2.3")
        self.assertEqual(installed.path, expected)
        self.assertTrue(os.access(expected, os.X_OK))

        unchanged = installer.install_miner("srbminer", update=True)

        self.assertEqual(unchanged.status, MinerInstallStatus.UNCHANGED)
        self.assertEqual(
            calls,
            [
                "https://api.github.com/repos/doktor83/SRBMiner-Multi/"
                "releases/latest",
                "https://example.test/srbminer.tar.gz",
                "https://api.github.com/repos/doktor83/SRBMiner-Multi/"
                "releases/latest",
            ],
        )

    def test_digest_failure_does_not_activate_downloaded_binary(self) -> None:
        archive = tar_gz("srbminer/SRBMiner-MULTI", b"binary")
        release = {
            "tag_name": "v1.0.0",
            "assets": [
                {
                    "name": "SRBMiner-Multi-1-0-0-Linux.tar.gz",
                    "browser_download_url": "https://example.test/srbminer.tar.gz",
                    "digest": f"sha256:{'0' * 64}",
                }
            ],
        }

        def opener(request: Any, *, timeout: float) -> FakeResponse:
            if request.full_url.endswith("/releases/latest"):
                return FakeResponse(json.dumps(release).encode())
            return FakeResponse(archive)

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
        )

        with self.assertRaises(MinerDigestError):
            installer.install_miner("srbminer")

        expected = self.layout.miner_binary("srbminer", "SRBMiner-MULTI")
        self.assertFalse(expected.exists())

    def test_miner_path_interface_and_manual_miner(self) -> None:
        installer = BaseApiInstallMiners(layout=self.layout)

        with self.assertRaises(MinerNotInstalledError):
            installer.get_miner_path("lpminer")

        result = installer.install_miner("lpminer")
        self.assertEqual(result.status, MinerInstallStatus.MANUAL)

        path = get_miner_path(
            "lpminer",
            layout=self.layout,
            require_installed=False,
        )
        info = get_miner_path_info("lpminer", layout=self.layout)
        self.assertEqual(path, self.data_dir / "miners/lpminer/lpminer")
        self.assertEqual(info["path"], str(path))
        self.assertFalse(info["executable"])

    def test_batch_collects_unknown_miner_failure(self) -> None:
        installer = BaseApiInstallMiners(layout=self.layout)

        results = installer.install_miners(["does-not-exist"])

        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].status, MinerInstallStatus.FAILED)
        self.assertIn("Unknown miner", results[0].error)


if __name__ == "__main__":
    unittest.main()
