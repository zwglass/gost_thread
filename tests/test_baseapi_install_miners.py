"""Tests for the Python miner installer API."""

from __future__ import annotations

import hashlib
import io
import json
import os
import sys
import tarfile
import tempfile
import unittest
from pathlib import Path
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit

import tomli_w

from gost_thread.base_apis.baseapi_install_miners import (
    BaseApiInstallMiners,
    MinerDownloadError,
    MinerDownloadSource,
    MinerDigestError,
    MinerInstallPhase,
    MinerInstallStatus,
    MinerNotInstalledError,
    get_miner_path,
    get_miner_path_info,
)
from gost_thread.base_utils.request_signature import (
    SIGNATURE_HEADERS,
    ReplayCache,
    verify_signed_request,
)
from gost_thread.base_utils.paths import PathLayout


class FakeResponse(io.BytesIO):
    def __init__(
        self,
        payload: bytes,
        *,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(payload)
        self.headers = headers or {}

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

    def test_reports_download_and_installation_progress(self) -> None:
        payload = b"#!/bin/sh\necho progress\n"
        events = []

        def opener(_request: Any, *, timeout: float) -> FakeResponse:
            self.assertGreater(timeout, 0)
            return FakeResponse(
                payload,
                headers={"Content-Length": str(len(payload))},
            )

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
            progress_callback=events.append,
        )

        results = installer.install_miners(["alpha-miner"])

        self.assertEqual(len(results), 1)
        self.assertEqual(events[0].phase, MinerInstallPhase.CHECKING)
        self.assertEqual(events[-1].phase, MinerInstallPhase.COMPLETED)
        download_events = [
            event
            for event in events
            if event.phase is MinerInstallPhase.DOWNLOADING
        ]
        self.assertTrue(download_events)
        self.assertEqual(download_events[-1].downloaded_bytes, len(payload))
        self.assertEqual(download_events[-1].total_bytes, len(payload))
        self.assertIn(
            MinerInstallPhase.INSTALLING,
            {event.phase for event in events},
        )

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

    def test_gateway_source_never_contacts_github_directly(self) -> None:
        archive = tar_gz(
            "srbminer/SRBMiner-MULTI",
            b"#!/bin/sh\necho gateway\n",
        )
        digest = hashlib.sha256(archive).hexdigest()
        node_id = "node-1"
        node_key = "node-signing-key-" + "x" * 32
        calls: list[str] = []

        def signed_headers(request: Any) -> dict[str, str]:
            raw_headers = {
                name.lower(): value
                for name, value in request.header_items()
            }
            return {
                name: raw_headers.get(name.lower(), "")
                for name in SIGNATURE_HEADERS
            }

        def verify(request: Any) -> None:
            parsed = urlsplit(request.full_url)
            target = parsed.path
            if parsed.query:
                target = f"{target}?{parsed.query}"
            identity = verify_signed_request(
                headers=signed_headers(request),
                method=request.get_method(),
                target=target,
                body=b"",
                secret=node_key,
                expected_node_id=node_id,
                max_age=60,
                replay_cache=ReplayCache(),
            )
            self.assertEqual(identity, f"node:{node_id}")

        def opener(request: Any, *, timeout: float) -> FakeResponse:
            self.assertGreater(timeout, 0)
            calls.append(request.full_url)
            verify(request)
            if request.full_url.endswith("/release"):
                return FakeResponse(
                    json.dumps(
                        {
                            "ok": True,
                            "data": {
                                "miner_id": "srbminer",
                                "release_tag": "v1.2.3",
                                "asset_name": (
                                    "SRBMiner-Multi-1-2-3-Linux.tar.gz"
                                ),
                                "sha256": digest,
                                "artifact_path": (
                                    "/api/v1/gateway/miners/srbminer/"
                                    f"artifacts/{digest}"
                                ),
                            },
                        }
                    ).encode()
                )
            return FakeResponse(archive)

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
            download_source=MinerDownloadSource.GATEWAY,
            gateway_url="https://gateway.example.com",
            node_id=node_id,
            node_signing_key=node_key,
        )

        result = installer.install_miner("srbminer")

        self.assertEqual(result.status, MinerInstallStatus.INSTALLED)
        self.assertTrue(result.path.is_file())
        self.assertTrue(
            all("gateway.example.com" in url for url in calls),
            calls,
        )
        self.assertEqual(len(calls), 2)
        metadata = (
            result.path.parent / ".gost-thread-release.env"
        ).read_text(encoding="utf-8")
        self.assertIn("DOWNLOAD_SOURCE='gateway'", metadata)

    def test_github_artifact_cache_is_immutable_and_verified(self) -> None:
        archive = tar_gz(
            "srbminer/SRBMiner-MULTI",
            b"#!/bin/sh\necho cached\n",
        )
        digest = hashlib.sha256(archive).hexdigest()
        asset_calls: list[str] = []
        release = {
            "tag_name": "v1.2.3",
            "assets": [
                {
                    "name": "SRBMiner-Multi-1-2-3-Linux.tar.gz",
                    "browser_download_url": (
                        "https://example.test/srbminer.tar.gz"
                    ),
                    "digest": f"sha256:{digest}",
                }
            ],
        }

        def opener(request: Any, *, timeout: float) -> FakeResponse:
            if request.full_url.endswith("/releases/latest"):
                return FakeResponse(json.dumps(release).encode())
            asset_calls.append(request.full_url)
            return FakeResponse(archive)

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
            download_source=MinerDownloadSource.GITHUB,
        )

        first = installer.resolve_github_artifact("srbminer")
        second = installer.resolve_github_artifact("srbminer")

        self.assertEqual(first.path, second.path)
        self.assertEqual(first.digest, digest)
        self.assertEqual(len(asset_calls), 1)
        self.assertEqual(
            first.path.parent,
            self.layout.miner_artifact_dir("srbminer", digest),
        )
        tampered = installer.get_cached_github_artifact(
            "srbminer",
            digest,
        )
        tampered.path.write_bytes(b"tampered")
        with self.assertRaises(MinerDigestError):
            installer.get_cached_github_artifact("srbminer", digest)

    def test_gateway_source_requires_node_credentials(self) -> None:
        installer = BaseApiInstallMiners(
            layout=self.layout,
            download_source=MinerDownloadSource.GATEWAY,
            gateway_url="https://gateway.example.com",
        )

        with self.assertRaisesRegex(MinerDownloadError, "GOST_THREAD_NODE_ID"):
            installer.install_miner("srbminer")

    def test_gateway_failure_does_not_fallback_to_github(self) -> None:
        calls: list[str] = []

        def opener(request: Any, *, timeout: float) -> FakeResponse:
            calls.append(request.full_url)
            raise URLError("gateway unavailable")

        installer = BaseApiInstallMiners(
            layout=self.layout,
            opener=opener,
            retry_delay=0,
            retries=1,
            download_source=MinerDownloadSource.GATEWAY,
            gateway_url="https://gateway.example.com",
            node_id="node-1",
            node_signing_key="node-signing-key-" + "x" * 32,
        )

        with self.assertRaises(MinerDownloadError):
            installer.install_miner("srbminer")

        self.assertEqual(len(calls), 1)
        self.assertIn("gateway.example.com", calls[0])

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

    def test_toml_catalog_controls_id_while_api_derives_paths(self) -> None:
        expected = self.layout.miner_binary("custom", "miner-bin")
        catalog = self.layout.config_dir / "miners.toml"
        catalog.parent.mkdir(parents=True)
        catalog.write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "miners": [
                        {
                            "id": "custom",
                            "source": "manual",
                            "install_type": "binary",
                            "binary_name": "miner-bin",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        expected.parent.mkdir(parents=True)
        expected.write_text("#!/bin/sh\n", encoding="utf-8")
        expected.chmod(0o755)

        installer = BaseApiInstallMiners(layout=self.layout)

        self.assertEqual(installer.miner_ids, ("custom",))
        self.assertEqual(installer.get_miner_path("custom"), expected)
        self.assertEqual(
            installer.get_miner_workdir("custom"),
            self.layout.miner_workdir("custom"),
        )
        self.assertEqual(
            installer.get_miner_path_info("custom")["workdir"],
            str(self.layout.miner_workdir("custom")),
        )

    def test_installs_toml_pearl_miner_service(self) -> None:
        template = self.root / "pearl-miner.toml.service"
        template.write_text(
            "[Service]\n"
            "Environment=GOST_THREAD_CONFIG_DIR=@CONFIG_DIR@\n"
            "Environment=GOST_THREAD_SCOPE=@SCOPE@\n"
            "Environment=GOST_THREAD_MINERS_DIR=@MINERS_DIR@\n"
            "ExecStart=@PYTHON@ -m gost_thread services exec pearl-miner "
            "--config-dir @CONFIG_DIR@ --scope @SCOPE@\n",
            encoding="utf-8",
        )
        systemd_dir = self.root / "systemd"
        installer = BaseApiInstallMiners(layout=self.layout)

        result = installer.install_service(
            systemd_dir=systemd_dir,
            template_file=template,
            systemctl_command=(sys.executable, "-c", "raise SystemExit(0)"),
        )

        self.assertTrue(result.enabled)
        self.assertEqual(result.unit_file, systemd_dir / "pearl-miner.service")
        content = result.unit_file.read_text(encoding="utf-8")
        self.assertIn(sys.executable, content)
        self.assertIn(str(self.layout.config_dir), content)
        self.assertIn(
            f"GOST_THREAD_SCOPE={self.layout.scope.value}",
            content,
        )
        self.assertIn(
            f"GOST_THREAD_MINERS_DIR={self.layout.miners_dir}",
            content,
        )


if __name__ == "__main__":
    unittest.main()
