"""Install, update, and locate Pearl miners in the user data directory.

The installer uses only Python standard-library networking and archive support,
stages every installation before activation, verifies published GitHub SHA-256
digests when available, and restores the previous installation if an archive
activation fails.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Final
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlparse
from urllib.request import Request, urlopen

from gost_thread.base_utils.paths import AppScope, PathLayout
from gost_thread.base_utils.request_signature import sign_request
from gost_thread.config import ConfigError, load_miner_catalog

DEFAULT_GITHUB_API_BASE: Final = "https://api.github.com"
DEFAULT_TIMEOUT_SECONDS: Final = 30.0
DEFAULT_DOWNLOAD_RETRIES: Final = 3
DEFAULT_RETRY_DELAY_SECONDS: Final = 0.25
DOWNLOAD_CHUNK_SIZE: Final = 1024 * 1024
RELEASE_METADATA_FILE: Final = ".gost-thread-release.env"
ARTIFACT_METADATA_FILE: Final = "artifact.json"

_MINER_ID_RE: Final = re.compile(r"^[a-z0-9][a-z0-9-]*$")
_SHA256_RE: Final = re.compile(r"^[0-9a-f]{64}$")
_URL_OPENER = Callable[..., Any]
_ARTIFACT_LOCKS: dict[str, threading.Lock] = {}
_ARTIFACT_LOCKS_GUARD: Final = threading.Lock()


class MinerInstallError(RuntimeError):
    """Base error for miner download, installation, and lookup operations."""


class UnknownMinerError(MinerInstallError):
    """Raised when a miner identifier is not registered."""


class MinerNotInstalledError(MinerInstallError, FileNotFoundError):
    """Raised when an executable is requested but is not installed."""


class MinerDownloadError(MinerInstallError):
    """Raised when a miner asset cannot be downloaded."""


class MinerAssetError(MinerInstallError):
    """Raised when a release asset cannot be selected or validated."""


class MinerDigestError(MinerInstallError):
    """Raised when a downloaded asset fails SHA-256 verification."""


class MinerArchiveError(MinerInstallError):
    """Raised when a downloaded archive is invalid or incomplete."""


class MinerSource(StrEnum):
    """How one miner is obtained."""

    MANUAL = "manual"
    FIXED = "fixed"
    GITHUB = "github"


class MinerDownloadSource(StrEnum):
    """Where this computer obtains GitHub miner artifacts."""

    AUTO = "auto"
    GITHUB = "github"
    GATEWAY = "gateway"


class MinerInstallType(StrEnum):
    """Payload layout produced by an installer."""

    BINARY = "binary"
    ARCHIVE_DIR = "archive-dir"


class MinerInstallStatus(StrEnum):
    """Outcome of one miner installation request."""

    INSTALLED = "installed"
    UPDATED = "updated"
    UNCHANGED = "unchanged"
    MANUAL = "manual"
    FAILED = "failed"


class MinerInstallPhase(StrEnum):
    """Observable stages of a miner installation."""

    CHECKING = "checking"
    RESOLVING = "resolving"
    DOWNLOADING = "downloading"
    VERIFYING = "verifying"
    INSTALLING = "installing"
    COMPLETED = "completed"
    FAILED = "failed"


@dataclass(frozen=True, slots=True)
class MinerInstallProgress:
    """One progress update emitted by a miner installation."""

    miner_id: str
    phase: MinerInstallPhase
    message: str = ""
    downloaded_bytes: int = 0
    total_bytes: int | None = None
    attempt: int = 1


MinerProgressCallback = Callable[[MinerInstallProgress], None]


@dataclass(frozen=True, slots=True)
class MinerSpec:
    """Built-in metadata required to install one miner."""

    miner_id: str
    source: MinerSource
    install_type: MinerInstallType
    binary_name: str
    github_repo: str | None = None
    asset_regex: str | None = None
    download_url: str | None = None

    def __post_init__(self) -> None:
        if _MINER_ID_RE.fullmatch(self.miner_id) is None:
            raise ValueError(f"Invalid miner id: {self.miner_id!r}")
        if not self.binary_name or Path(self.binary_name).name != self.binary_name:
            raise ValueError(f"Invalid miner binary name: {self.binary_name!r}")
        if self.source is MinerSource.GITHUB and (
            not self.github_repo or not self.asset_regex
        ):
            raise ValueError(
                f"GitHub miner {self.miner_id!r} requires repo and asset regex"
            )
        if self.source is MinerSource.FIXED and not self.download_url:
            raise ValueError(
                f"Fixed miner {self.miner_id!r} requires a download URL"
            )


@dataclass(frozen=True, slots=True)
class MinerInstallResult:
    """JSON-serializable result of one installation request."""

    miner_id: str
    status: MinerInstallStatus
    path: Path
    version: str | None = None
    asset_name: str | None = None
    message: str = ""
    error: str | None = None

    @property
    def succeeded(self) -> bool:
        return self.status is not MinerInstallStatus.FAILED

    def to_dict(self) -> dict[str, Any]:
        return {
            "miner_id": self.miner_id,
            "status": self.status.value,
            "path": str(self.path),
            "version": self.version,
            "asset_name": self.asset_name,
            "message": self.message,
            "error": self.error,
            "succeeded": self.succeeded,
        }


@dataclass(frozen=True, slots=True)
class MinerServiceInstallResult:
    unit_file: Path
    enabled: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "unit_file": str(self.unit_file),
            "enabled": self.enabled,
        }


@dataclass(frozen=True, slots=True)
class _SelectedAsset:
    name: str
    url: str
    digest: str
    gateway_api: bool = False


@dataclass(frozen=True, slots=True)
class MinerArtifact:
    """One verified miner artifact from the gateway cache."""

    miner_id: str
    release_tag: str
    asset_name: str
    digest: str
    path: Path
    size: int

    @property
    def digest_value(self) -> str:
        return f"sha256:{self.digest}"

    @property
    def artifact_path(self) -> str:
        return (
            f"/api/v1/gateway/miners/{self.miner_id}"
            f"/artifacts/{self.digest}"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "miner_id": self.miner_id,
            "release_tag": self.release_tag,
            "asset_name": self.asset_name,
            "sha256": self.digest,
            "digest": self.digest_value,
            "size": self.size,
            "artifact_path": self.artifact_path,
        }


MINER_SPECS: Final = (
    MinerSpec(
        miner_id="lpminer",
        source=MinerSource.MANUAL,
        install_type=MinerInstallType.BINARY,
        binary_name="lpminer",
    ),
    MinerSpec(
        miner_id="alpha-miner",
        source=MinerSource.FIXED,
        install_type=MinerInstallType.BINARY,
        binary_name="alpha-miner",
        download_url="https://pearl.alphapool.tech/downloads/alpha-miner",
    ),
    MinerSpec(
        miner_id="wildrig",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="wildrig-multi",
        github_repo="andru-kun/wildrig-multi",
        asset_regex=(
            r"^wildrig-multi-linux-[0-9]+\.[0-9]+\.[0-9]+"
            r"(\.[0-9]+)?\.tar\.gz$"
        ),
    ),
    MinerSpec(
        miner_id="pearlfortune",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="miner-cuda13",
        github_repo="pearlfortune/pearl-miner",
        asset_regex=(
            r"^pearlfortune-v[0-9]+\.[0-9]+\.[0-9]+"
            r"(fix)?\.tar\.gz$"
        ),
    ),
    MinerSpec(
        miner_id="peakminer",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="peakminer",
        github_repo="peakminer/peakminer",
        asset_regex=r"^peakminer-[0-9]+\.[0-9]+\.[0-9]+\.tar\.gz$",
    ),
    MinerSpec(
        miner_id="srbminer",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="SRBMiner-MULTI",
        github_repo="doktor83/SRBMiner-Multi",
        asset_regex=(
            r"^SRBMiner-Multi-[0-9]+-[0-9]+-[0-9]+-Linux\.tar\.gz$"
        ),
    ),
    MinerSpec(
        miner_id="krig-miner",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="krig-miner",
        github_repo="kryptex/krig-miner",
        asset_regex=(
            r"^krig-miner-[0-9]+\.[0-9]+\.[0-9]+-linux-x64\.tar\.gz$"
        ),
    ),
    MinerSpec(
        miner_id="onezerominer",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="onezerominer",
        github_repo="OneZeroMiner/onezerominer",
        asset_regex=(
            r"^onezerominer-linux-[0-9]+\.[0-9]+\.[0-9]+\.tar\.gz$"
        ),
    ),
    MinerSpec(
        miner_id="mhminer",
        source=MinerSource.GITHUB,
        install_type=MinerInstallType.ARCHIVE_DIR,
        binary_name="mhminer",
        github_repo="MH-Miner-Official/MH-Miner-Releases",
        asset_regex=(
            r"^MH-Miner-[0-9]+\.[0-9]+\.[0-9]+"
            r"(fix)?-Linux\.tar\.gz$"
        ),
    ),
)

MINER_IDS: Final = tuple(spec.miner_id for spec in MINER_SPECS)
_MINER_BY_ID: Final = {spec.miner_id: spec for spec in MINER_SPECS}


def get_miner_spec(miner_id: str) -> MinerSpec:
    """Return metadata for one registered miner."""

    try:
        return _MINER_BY_ID[miner_id]
    except KeyError as exc:
        available = ", ".join(MINER_IDS)
        raise UnknownMinerError(
            f"Unknown miner {miner_id!r}; available miners: {available}"
        ) from exc


class BaseApiInstallMiners:
    """Install, update, and resolve miners under one user data layout."""

    def __init__(
        self,
        *,
        layout: PathLayout | None = None,
        github_api_base: str = DEFAULT_GITHUB_API_BASE,
        timeout: float = DEFAULT_TIMEOUT_SECONDS,
        retries: int = DEFAULT_DOWNLOAD_RETRIES,
        retry_delay: float = DEFAULT_RETRY_DELAY_SECONDS,
        github_token: str | None = None,
        catalog_file: str | os.PathLike[str] | None = None,
        opener: _URL_OPENER | None = None,
        download_source: MinerDownloadSource | str | None = None,
        gateway_url: str | None = None,
        node_id: str | None = None,
        node_signing_key: str | None = None,
        environ: Mapping[str, str] | None = None,
        progress_callback: MinerProgressCallback | None = None,
    ) -> None:
        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if retries < 1:
            raise ValueError("retries must be at least one")
        if retry_delay < 0:
            raise ValueError("retry_delay must not be negative")

        # The default is deliberately independent of legacy PEARL_MINERS_DIR
        # overrides: every Python-managed miner lives below user_data_dir.
        self.layout = layout or PathLayout(scope=AppScope.USER)
        self.github_api_base = github_api_base.rstrip("/")
        self.timeout = timeout
        self.retries = retries
        self.retry_delay = retry_delay
        self.github_token = (
            github_token
            if github_token is not None
            else os.environ.get("GITHUB_TOKEN")
        )
        self.environment = os.environ if environ is None else environ
        role = self.environment.get("GOST_THREAD_ROLE", "").strip().lower()
        explicit_source = (
            download_source
            if download_source is not None
            else self.environment.get("GOST_THREAD_MINER_DOWNLOAD_SOURCE")
        )
        if explicit_source is None or not str(explicit_source).strip():
            explicit_source = (
                MinerDownloadSource.GATEWAY
                if role == "node"
                else (
                    MinerDownloadSource.GITHUB
                    if role == "gateway"
                    else MinerDownloadSource.AUTO
                )
            )
        try:
            self.download_source = MinerDownloadSource(
                str(explicit_source).strip().lower()
            )
        except ValueError as exc:
            raise ValueError(
                "download_source must be one of: "
                "auto, github, gateway"
            ) from exc
        selected_gateway = (
            gateway_url
            if gateway_url is not None
            else self.environment.get("GOST_THREAD_GATEWAY_URL")
        )
        self.gateway_url = (
            selected_gateway.strip().rstrip("/")
            if selected_gateway is not None and selected_gateway.strip()
            else None
        )
        self.node_id = (
            node_id
            if node_id is not None
            else self.environment.get("GOST_THREAD_NODE_ID")
        )
        if self.node_id is not None:
            self.node_id = self.node_id.strip() or None
        self.node_signing_key = (
            node_signing_key
            if node_signing_key is not None
            else self.environment.get("GOST_THREAD_NODE_SIGNING_KEY")
        )
        if self.node_signing_key is not None:
            self.node_signing_key = self.node_signing_key.strip() or None
        if self.download_source is MinerDownloadSource.AUTO:
            if role == "node":
                self.download_source = MinerDownloadSource.GATEWAY
            elif role == "gateway":
                self.download_source = MinerDownloadSource.GITHUB
            else:
                self.download_source = (
                    MinerDownloadSource.GATEWAY
                    if self.gateway_url is not None
                    else MinerDownloadSource.GITHUB
                )
        if (
            role == "node"
            and self.download_source is MinerDownloadSource.GITHUB
        ):
            raise ValueError(
                "node role must use the identity gateway for GitHub miners"
            )
        selected_catalog = Path(
            catalog_file
            if catalog_file is not None
            else self.layout.config_dir / "miners.toml"
        )
        if selected_catalog.is_file():
            try:
                catalog = load_miner_catalog(selected_catalog)
            except ConfigError as exc:
                raise MinerInstallError(str(exc)) from exc
            self._miner_specs = {
                entry.miner_id: MinerSpec(
                    miner_id=entry.miner_id,
                    source=MinerSource(entry.source),
                    install_type=MinerInstallType(entry.install_type),
                    binary_name=entry.binary_name,
                    github_repo=entry.github_repo or None,
                    asset_regex=entry.asset_regex or None,
                    download_url=entry.download_url or None,
                )
                for entry in catalog.miners
            }
        else:
            self._miner_specs = dict(_MINER_BY_ID)
        self.miner_ids = tuple(self._miner_specs)
        self._opener = opener
        self._progress_callback = progress_callback

    @property
    def miners_dir(self) -> Path:
        """Return the common user-data installation root."""

        return self.layout.miners_dir

    def install_miner(
        self,
        miner_id: str,
        *,
        update: bool = False,
        asset_name: str | None = None,
    ) -> MinerInstallResult:
        """Install or update one miner.

        Existing installations are left untouched unless ``update=True``.
        Fixed-URL miners remain pinned even when ``update=True``.
        """

        spec = self._get_miner_spec(miner_id)
        path = self.get_miner_path(miner_id, require_installed=False)
        installed = self._is_executable(path)

        if spec.source is MinerSource.MANUAL:
            message = (
                f"{miner_id} is manually managed and was left unchanged"
                if installed
                else (
                    f"{miner_id} is manually managed; "
                    "automatic installation is disabled"
                )
            )
            return MinerInstallResult(
                miner_id=miner_id,
                status=MinerInstallStatus.MANUAL,
                path=path,
                message=message,
            )

        if spec.source is MinerSource.FIXED:
            if installed:
                message = (
                    f"{miner_id} uses a fixed URL and remains pinned"
                    if update
                    else f"{miner_id} is already installed"
                )
                return MinerInstallResult(
                    miner_id=miner_id,
                    status=MinerInstallStatus.UNCHANGED,
                    path=path,
                    version="fixed",
                    message=message,
                )
            url = self._require_text(spec.download_url, "download URL")
            installed_path = self._install_payload(
                spec,
                url=url,
                asset_name=self._asset_name_from_url(url),
                release_tag="fixed",
                digest="",
                download_source="fixed",
            )
            return MinerInstallResult(
                miner_id=miner_id,
                status=MinerInstallStatus.INSTALLED,
                path=installed_path,
                version="fixed",
                asset_name=self._asset_name_from_url(url),
                message=f"Installed fixed version of {miner_id}",
            )

        if installed and not update:
            metadata = self._read_release_metadata(self._spec_workdir(spec))
            return MinerInstallResult(
                miner_id=miner_id,
                status=MinerInstallStatus.UNCHANGED,
                path=path,
                version=metadata.get("RELEASE_TAG"),
                asset_name=metadata.get("ASSET_NAME"),
                message=f"{miner_id} is already installed",
            )

        release, selected = self._resolve_github_asset(
            spec,
            requested_name=asset_name,
        )
        release_tag = self._require_text(
            release.get("tag_name"),
            "GitHub release tag",
        )
        metadata = self._read_release_metadata(self._spec_workdir(spec))
        if (
            installed
            and metadata.get("RELEASE_TAG") == release_tag
            and metadata.get("ASSET_NAME") == selected.name
            and (
                not selected.digest
                or metadata.get("ASSET_DIGEST") == selected.digest
            )
        ):
            return MinerInstallResult(
                miner_id=miner_id,
                status=MinerInstallStatus.UNCHANGED,
                path=path,
                version=release_tag,
                asset_name=selected.name,
                message=(
                    f"{miner_id} is already at the latest Release "
                    f"{release_tag} ({selected.name})"
                ),
            )

        installed_path = self._install_payload(
            spec,
            url=selected.url,
            asset_name=selected.name,
            release_tag=release_tag,
            digest=selected.digest,
            gateway_api=selected.gateway_api,
            download_source=self.download_source.value,
        )
        status = (
            MinerInstallStatus.UPDATED
            if installed
            else MinerInstallStatus.INSTALLED
        )
        verb = "Updated" if status is MinerInstallStatus.UPDATED else "Installed"
        return MinerInstallResult(
            miner_id=miner_id,
            status=status,
            path=installed_path,
            version=release_tag,
            asset_name=selected.name,
            message=f"{verb} {miner_id} Release {release_tag} ({selected.name})",
        )

    def install_miners(
        self,
        miner_ids: Sequence[str] | None = None,
        *,
        update: bool = False,
    ) -> tuple[MinerInstallResult, ...]:
        """Install several miners, collecting failures without stopping early."""

        selected = self.miner_ids if miner_ids is None else tuple(miner_ids)
        if not selected:
            raise ValueError("miner_ids must contain at least one miner")

        results: list[MinerInstallResult] = []
        for miner_id in selected:
            self._notify_progress(
                miner_id,
                MinerInstallPhase.CHECKING,
                message="checking installation",
            )
            try:
                result = self.install_miner(miner_id, update=update)
            except MinerInstallError as exc:
                try:
                    path = self.get_miner_path(miner_id, require_installed=False)
                except MinerInstallError:
                    path = self.miners_dir
                result = MinerInstallResult(
                    miner_id=miner_id,
                    status=MinerInstallStatus.FAILED,
                    path=path,
                    message=f"Installation failed for {miner_id}",
                    error=str(exc),
                )
            results.append(result)
            if result.succeeded:
                self._notify_progress(
                    miner_id,
                    MinerInstallPhase.COMPLETED,
                    message=result.message,
                )
            else:
                self._notify_progress(
                    miner_id,
                    MinerInstallPhase.FAILED,
                    message=result.error or result.message,
                )
        return tuple(results)

    def get_miner_path(
        self,
        miner_id: str,
        *,
        require_installed: bool = True,
    ) -> Path:
        """Return the executable path for a registered miner.

        With ``require_installed=True`` the returned path must exist and be
        executable. Pass ``False`` to resolve the expected path before install.
        """

        spec = self._get_miner_spec(miner_id)
        path = self._spec_binary(spec)
        if require_installed and not self._is_executable(path):
            raise MinerNotInstalledError(
                f"Miner {miner_id!r} is not installed at {path}"
            )
        return path

    def get_miner_workdir(self, miner_id: str) -> Path:
        """Return the API-owned working directory for a registered miner."""

        return self._spec_workdir(self._get_miner_spec(miner_id))

    def get_miner_path_info(self, miner_id: str) -> dict[str, Any]:
        """Return a JSON-serializable executable path snapshot."""

        spec = self._get_miner_spec(miner_id)
        path = self.get_miner_path(miner_id, require_installed=False)
        metadata = self._read_release_metadata(self._spec_workdir(spec))
        return {
            "miner_id": miner_id,
            "path": str(path),
            "workdir": str(self._spec_workdir(spec)),
            "binary_name": spec.binary_name,
            "exists": path.is_file(),
            "executable": self._is_executable(path),
            "version": metadata.get("RELEASE_TAG"),
            "asset_name": metadata.get("ASSET_NAME"),
        }

    def resolve_github_artifact(
        self,
        miner_id: str,
        *,
        asset_name: str | None = None,
    ) -> MinerArtifact:
        """Resolve and cache the latest GitHub artifact on this gateway."""

        spec = self._get_miner_spec(miner_id)
        if spec.source is not MinerSource.GITHUB:
            raise MinerAssetError(
                f"Miner {miner_id!r} does not use GitHub artifacts"
            )
        lock = self._artifact_lock(miner_id)
        with lock:
            release, selected = self._resolve_github_asset(
                spec,
                requested_name=asset_name,
                force_github=True,
            )
            release_tag = self._require_text(
                release.get("tag_name"),
                "GitHub release tag",
            )
            cached_name = self._safe_filename(selected.name)
            expected_digest = (
                selected.digest.removeprefix("sha256:")
                if selected.digest.startswith("sha256:")
                else ""
            )
            if _SHA256_RE.fullmatch(expected_digest):
                existing = self.layout.miner_artifact_dir(
                    miner_id,
                    expected_digest,
                )
                if existing.exists():
                    try:
                        cached = self._artifact_from_directory(spec, existing)
                    except (MinerAssetError, MinerDigestError):
                        shutil.rmtree(existing, ignore_errors=True)
                    else:
                        if (
                            cached.release_tag == release_tag
                            and cached.asset_name == cached_name
                        ):
                            return cached
            artifact_parent = self.layout.artifacts_dir / miner_id
            artifact_parent.mkdir(parents=True, exist_ok=True, mode=0o755)
            staging = Path(
                tempfile.mkdtemp(
                    prefix=f".{miner_id}.artifact.",
                    dir=artifact_parent,
                )
            )
            try:
                downloaded = staging / self._safe_filename(selected.name)
                self._download_file(
                    selected.url,
                    downloaded,
                    miner_id=miner_id,
                    label=f"{miner_id} ({selected.name})",
                    gateway_api=selected.gateway_api,
                )
                self._verify_digest(
                    downloaded,
                    selected.digest,
                    miner_id=miner_id,
                )
                digest = self._sha256_file(downloaded)
                destination = self.layout.miner_artifact_dir(miner_id, digest)
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
                if destination.exists():
                    try:
                        cached = self._artifact_from_directory(
                            spec,
                            destination,
                        )
                    except (MinerAssetError, MinerDigestError):
                        shutil.rmtree(destination, ignore_errors=True)
                    else:
                        if (
                            cached.release_tag == release_tag
                            and cached.asset_name == cached_name
                        ):
                            return cached
                        shutil.rmtree(destination)
                metadata = {
                    "miner_id": miner_id,
                    "release_tag": release_tag,
                    "asset_name": cached_name,
                    "sha256": digest,
                    "size": downloaded.stat().st_size,
                }
                self._write_artifact_metadata(staging, metadata)
                os.replace(staging, destination)
                return MinerArtifact(
                    miner_id=miner_id,
                    release_tag=release_tag,
                    asset_name=cached_name,
                    digest=digest,
                    path=destination / cached_name,
                    size=metadata["size"],
                )
            finally:
                shutil.rmtree(staging, ignore_errors=True)

    def get_cached_github_artifact(
        self,
        miner_id: str,
        digest: str,
    ) -> MinerArtifact:
        """Return one already-cached, integrity-checked gateway artifact."""

        spec = self._get_miner_spec(miner_id)
        if spec.source is not MinerSource.GITHUB:
            raise MinerAssetError(
                f"Miner {miner_id!r} does not use GitHub artifacts"
            )
        normalized = digest.removeprefix("sha256:")
        if _SHA256_RE.fullmatch(normalized) is None:
            raise MinerAssetError(f"Invalid artifact digest: {digest!r}")
        destination = self.layout.miner_artifact_dir(miner_id, normalized)
        return self._artifact_from_directory(spec, destination)

    def install_service(
        self,
        *,
        config_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str],
        template_file: str | os.PathLike[str] | None = None,
        python_executable: str | os.PathLike[str] | None = None,
        systemctl_command: str | Sequence[str] | None = None,
        use_sudo: bool = False,
        timeout: float = 30.0,
    ) -> MinerServiceInstallResult:
        """Install and enable the TOML-based Pearl miner systemd unit."""

        if timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        selected_template = Path(
            template_file
            if template_file is not None
            else Path(__file__).resolve().parents[3]
            / "systemd/pearl-miner.toml.service"
        )
        try:
            content = selected_template.read_text(encoding="utf-8")
        except OSError as exc:
            raise MinerInstallError(
                f"Unable to read miner service template {selected_template}: {exc}"
            ) from exc
        selected_config_dir = Path(
            config_dir if config_dir is not None else self.layout.config_dir
        ).resolve(strict=False)
        rendered = content.replace(
            "@PYTHON@",
            str(python_executable or sys.executable),
        ).replace(
            "@CONFIG_DIR@",
            str(selected_config_dir),
        ).replace(
            "@SCOPE@",
            self.layout.scope.value,
        ).replace(
            "@MINERS_DIR@",
            str(self.layout.miners_dir),
        )

        unit_file = Path(systemd_dir) / "pearl-miner.service"
        unit_file.parent.mkdir(parents=True, exist_ok=True)
        temporary = unit_file.with_name(f".{unit_file.name}.tmp")
        try:
            temporary.write_text(rendered, encoding="utf-8")
            os.chmod(temporary, 0o644)
            os.replace(temporary, unit_file)
        except OSError as exc:
            temporary.unlink(missing_ok=True)
            raise MinerInstallError(
                f"Unable to install miner service {unit_file}: {exc}"
            ) from exc

        if systemctl_command is None:
            command = ("systemctl",)
        elif isinstance(systemctl_command, str):
            command = tuple(shlex.split(systemctl_command))
        else:
            command = tuple(systemctl_command)
        prefix = ("sudo",) if use_sudo else ()
        for arguments in (
            (*prefix, *command, "daemon-reload"),
            (*prefix, *command, "enable", "pearl-miner.service"),
        ):
            try:
                completed = subprocess.run(
                    arguments,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
            except OSError as exc:
                raise MinerInstallError(
                    f"Unable to run {arguments[0]}: {exc}"
                ) from exc
            if completed.returncode != 0:
                detail = (completed.stderr or completed.stdout).strip()
                raise MinerInstallError(
                    f"systemctl {' '.join(arguments[-2:])} failed: {detail}"
                )
        return MinerServiceInstallResult(unit_file=unit_file, enabled=True)

    def _get_miner_spec(self, miner_id: str) -> MinerSpec:
        try:
            return self._miner_specs[miner_id]
        except KeyError as exc:
            available = ", ".join(self.miner_ids)
            raise UnknownMinerError(
                f"Unknown miner {miner_id!r}; available miners: {available}"
            ) from exc

    def _spec_binary(self, spec: MinerSpec) -> Path:
        return self.layout.miner_binary(spec.miner_id, spec.binary_name)

    def _spec_workdir(self, spec: MinerSpec) -> Path:
        return self.layout.miner_workdir(spec.miner_id)

    def _resolve_github_asset(
        self,
        spec: MinerSpec,
        *,
        requested_name: str | None,
        force_github: bool = False,
    ) -> tuple[Mapping[str, Any], _SelectedAsset]:
        self._notify_progress(
            spec.miner_id,
            MinerInstallPhase.RESOLVING,
            message="resolving latest Release",
        )
        if not force_github and self.download_source is MinerDownloadSource.GATEWAY:
            return self._gateway_github_asset(
                spec,
                requested_name=requested_name,
            )
        release = self._latest_github_release(spec)
        selected = self._select_github_asset(
            spec,
            release,
            requested_name=requested_name,
        )
        return release, selected

    def _gateway_github_asset(
        self,
        spec: MinerSpec,
        *,
        requested_name: str | None,
    ) -> tuple[Mapping[str, Any], _SelectedAsset]:
        gateway_url = self._required_gateway_url()
        url = (
            f"{gateway_url}/api/v1/gateway/miners/"
            f"{spec.miner_id}/release"
        )
        if requested_name is not None:
            url = f"{url}?{urlencode({'asset_name': requested_name})}"
        response = self._request_bytes(
            url,
            github_api=False,
            gateway_api=True,
            label=f"gateway Release for {spec.miner_id}",
        )
        try:
            payload = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MinerAssetError(
                f"Gateway returned invalid JSON for {spec.miner_id}: {exc}"
            ) from exc
        data = payload.get("data") if isinstance(payload, Mapping) else None
        if isinstance(payload, Mapping) and payload.get("ok") is False:
            error = payload.get("error")
            message = (
                str(error.get("message"))
                if isinstance(error, Mapping)
                else "unknown gateway error"
            )
            raise MinerDownloadError(
                f"Gateway could not resolve {spec.miner_id}: {message}"
            )
        if not isinstance(data, Mapping):
            raise MinerAssetError(
                f"Gateway Release response for {spec.miner_id} has no data"
            )
        release_tag = self._require_text(
            data.get("release_tag"),
            "gateway release tag",
        )
        asset_name = self._safe_filename(
            self._require_text(data.get("asset_name"), "gateway asset name")
        )
        try:
            asset_matches = re.search(
                self._require_text(spec.asset_regex, "asset regex"),
                asset_name,
            )
        except re.error as exc:
            raise MinerAssetError(
                f"Invalid asset regex for {spec.miner_id}: {exc}"
            ) from exc
        if asset_matches is None:
            raise MinerAssetError(
                f"Gateway returned an unexpected asset name for "
                f"{spec.miner_id}: {asset_name}"
            )
        digest = self._require_text(
            data.get("sha256"),
            "gateway artifact SHA-256",
        )
        if _SHA256_RE.fullmatch(digest) is None:
            raise MinerAssetError(
                f"Gateway returned an invalid SHA-256 for {spec.miner_id}"
            )
        expected_path = (
            f"/api/v1/gateway/miners/{spec.miner_id}/artifacts/{digest}"
        )
        artifact_path = self._require_text(
            data.get("artifact_path"),
            "gateway artifact path",
        )
        if artifact_path != expected_path:
            raise MinerAssetError(
                f"Gateway returned an unexpected artifact path for "
                f"{spec.miner_id}"
            )
        return (
            {"tag_name": release_tag},
            _SelectedAsset(
                name=asset_name,
                url=f"{gateway_url}{artifact_path}",
                digest=f"sha256:{digest}",
                gateway_api=True,
            ),
        )

    @staticmethod
    def _artifact_lock(miner_id: str) -> threading.Lock:
        with _ARTIFACT_LOCKS_GUARD:
            return _ARTIFACT_LOCKS.setdefault(miner_id, threading.Lock())

    def _latest_github_release(self, spec: MinerSpec) -> Mapping[str, Any]:
        repo = self._require_text(spec.github_repo, "GitHub repository")
        url = f"{self.github_api_base}/repos/{repo}/releases/latest"
        response = self._request_bytes(
            url,
            github_api=True,
            label=f"latest GitHub Release for {repo}",
        )
        try:
            payload = json.loads(response.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MinerAssetError(
                f"GitHub returned invalid JSON for {repo}: {exc}"
            ) from exc
        if not isinstance(payload, Mapping):
            raise MinerAssetError(
                f"GitHub release response for {repo} is not an object"
            )
        return payload

    def _select_github_asset(
        self,
        spec: MinerSpec,
        release: Mapping[str, Any],
        *,
        requested_name: str | None,
    ) -> _SelectedAsset:
        regex_text = self._require_text(spec.asset_regex, "asset regex")
        try:
            regex = re.compile(regex_text)
        except re.error as exc:
            raise MinerAssetError(
                f"Invalid asset regex for {spec.miner_id}: {exc}"
            ) from exc

        raw_assets = release.get("assets")
        if not isinstance(raw_assets, list):
            raise MinerAssetError(
                f"GitHub release for {spec.miner_id} has no asset list"
            )
        matching = [
            asset
            for asset in raw_assets
            if isinstance(asset, Mapping)
            and isinstance(asset.get("name"), str)
            and regex.search(asset["name"]) is not None
        ]
        if requested_name is not None:
            matching = [
                asset for asset in matching if asset["name"] == requested_name
            ]
        if not matching:
            names = [
                str(asset.get("name"))
                for asset in raw_assets
                if isinstance(asset, Mapping)
            ]
            details = ", ".join(names) if names else "none"
            raise MinerAssetError(
                f"No asset for {spec.miner_id} matched "
                f"{requested_name or regex_text!r}; release assets: {details}"
            )
        if len(matching) > 1:
            names = ", ".join(str(asset["name"]) for asset in matching)
            raise MinerAssetError(
                f"Multiple assets for {spec.miner_id} matched; pass asset_name "
                f"to select one: {names}"
            )

        asset = matching[0]
        name = self._require_text(asset.get("name"), "GitHub asset name")
        url = self._require_text(
            asset.get("browser_download_url"),
            "GitHub asset download URL",
        )
        digest_value = asset.get("digest", "")
        digest = "" if digest_value is None else str(digest_value)
        return _SelectedAsset(name=name, url=url, digest=digest)

    def _install_payload(
        self,
        spec: MinerSpec,
        *,
        url: str,
        asset_name: str,
        release_tag: str,
        digest: str,
        gateway_api: bool = False,
        download_source: str = "",
    ) -> Path:
        download_dir = self.layout.miner_download_dir(spec.miner_id)
        download_dir.mkdir(parents=True, exist_ok=True, mode=0o755)
        work_root = Path(
            tempfile.mkdtemp(
                prefix=f"{spec.miner_id}-",
                dir=download_dir,
            )
        )
        try:
            downloaded = work_root / self._safe_filename(asset_name)
            self._download_file(
                url,
                downloaded,
                miner_id=spec.miner_id,
                label=f"{spec.miner_id} ({asset_name})",
                gateway_api=gateway_api,
            )
            self._verify_digest(
                downloaded,
                digest,
                miner_id=spec.miner_id,
            )
            self._notify_progress(
                spec.miner_id,
                MinerInstallPhase.INSTALLING,
                message="installing downloaded payload",
                downloaded_bytes=downloaded.stat().st_size,
            )

            if spec.install_type is MinerInstallType.BINARY:
                return self._install_binary_payload(
                    spec,
                    downloaded,
                    release_tag=release_tag,
                    asset_name=asset_name,
                    digest=digest,
                    download_source=download_source,
                )
            return self._install_archive_payload(
                spec,
                downloaded,
                work_root=work_root,
                release_tag=release_tag,
                asset_name=asset_name,
                digest=digest,
                download_source=download_source,
            )
        finally:
            shutil.rmtree(work_root, ignore_errors=True)

    def _install_binary_payload(
        self,
        spec: MinerSpec,
        downloaded: Path,
        *,
        release_tag: str,
        asset_name: str,
        digest: str,
        download_source: str,
    ) -> Path:
        workdir = self._spec_workdir(spec)
        workdir.mkdir(parents=True, exist_ok=True, mode=0o755)
        destination = self._spec_binary(spec)
        staged = workdir / f".{spec.binary_name}.new.{uuid.uuid4().hex}"
        try:
            shutil.copyfile(downloaded, staged)
            os.chmod(staged, 0o755)
            os.replace(staged, destination)
        except OSError as exc:
            staged.unlink(missing_ok=True)
            raise MinerInstallError(
                f"Unable to activate binary for {spec.miner_id}: {exc}"
            ) from exc

        self._write_release_metadata(
            workdir,
            source=spec.source.value,
            release_tag=release_tag,
            asset_name=asset_name,
            digest=digest,
            download_source=download_source,
        )
        return destination

    def _install_archive_payload(
        self,
        spec: MinerSpec,
        downloaded: Path,
        *,
        work_root: Path,
        release_tag: str,
        asset_name: str,
        digest: str,
        download_source: str,
    ) -> Path:
        extract_dir = work_root / "extracted"
        extract_dir.mkdir()
        try:
            with tarfile.open(downloaded, mode="r:*") as archive:
                archive.extractall(extract_dir, filter="data")
        except (tarfile.TarError, OSError) as exc:
            raise MinerArchiveError(
                f"Downloaded asset is not a valid archive for "
                f"{spec.miner_id}: {asset_name}: {exc}"
            ) from exc

        candidates = sorted(
            path
            for path in extract_dir.rglob(spec.binary_name)
            if path.is_file()
        )
        if not candidates:
            raise MinerArchiveError(
                f"Could not find {spec.binary_name} inside {asset_name}"
            )
        extracted_binary = candidates[0]
        payload_root = extracted_binary.parent

        workdir = self._spec_workdir(spec)
        workdir.parent.mkdir(parents=True, exist_ok=True, mode=0o755)
        staged_dir = Path(
            tempfile.mkdtemp(
                prefix=f".{spec.miner_id}.new.",
                dir=workdir.parent,
            )
        )
        try:
            shutil.copytree(
                payload_root,
                staged_dir,
                dirs_exist_ok=True,
                symlinks=True,
            )
            staged_binary = self.layout.safe_join(
                staged_dir,
                spec.binary_name,
            )
            if not staged_binary.is_file():
                raise MinerArchiveError(
                    f"Staged archive for {spec.miner_id} has no "
                    f"{spec.binary_name}"
                )
            os.chmod(staged_binary, 0o755)
            self._write_release_metadata(
                staged_dir,
                source=spec.source.value,
                release_tag=release_tag,
                asset_name=asset_name,
                digest=digest,
                download_source=download_source,
            )
            self._activate_directory(staged_dir, workdir)
        except Exception:
            shutil.rmtree(staged_dir, ignore_errors=True)
            raise
        return self._spec_binary(spec)

    def _activate_directory(self, staged: Path, destination: Path) -> None:
        backup = destination.parent / (
            f".{destination.name}.backup.{uuid.uuid4().hex}"
        )
        had_destination = destination.exists()
        try:
            if had_destination:
                os.replace(destination, backup)
            os.replace(staged, destination)
        except OSError as exc:
            if had_destination and backup.exists():
                if destination.exists():
                    shutil.rmtree(destination, ignore_errors=True)
                os.replace(backup, destination)
            raise MinerInstallError(
                f"Unable to activate miner directory {destination}: {exc}"
            ) from exc
        if backup.exists():
            shutil.rmtree(backup)

    def _download_file(
        self,
        url: str,
        destination: Path,
        *,
        miner_id: str,
        label: str,
        gateway_api: bool = False,
    ) -> None:
        errors: list[str] = []
        self._notify_progress(
            miner_id,
            MinerInstallPhase.DOWNLOADING,
            message=label,
        )
        for attempt in range(1, self.retries + 1):
            downloaded_bytes = 0
            last_update = 0.0
            try:
                with self._open(
                    url,
                    gateway_api=gateway_api,
                ) as response, destination.open("wb") as output:
                    total_bytes = self._response_content_length(response)
                    self._notify_progress(
                        miner_id,
                        MinerInstallPhase.DOWNLOADING,
                        message=label,
                        total_bytes=total_bytes,
                        attempt=attempt,
                    )
                    while chunk := response.read(DOWNLOAD_CHUNK_SIZE):
                        output.write(chunk)
                        downloaded_bytes += len(chunk)
                        now = time.monotonic()
                        if (
                            now - last_update >= 0.25
                            or (
                                total_bytes is not None
                                and downloaded_bytes >= total_bytes
                            )
                        ):
                            self._notify_progress(
                                miner_id,
                                MinerInstallPhase.DOWNLOADING,
                                message=label,
                                downloaded_bytes=downloaded_bytes,
                                total_bytes=total_bytes,
                                attempt=attempt,
                            )
                            last_update = now
                if destination.is_file() and destination.stat().st_size > 0:
                    self._notify_progress(
                        miner_id,
                        MinerInstallPhase.DOWNLOADING,
                        message=label,
                        downloaded_bytes=downloaded_bytes,
                        total_bytes=total_bytes,
                        attempt=attempt,
                    )
                    return
                errors.append("downloaded file is empty")
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                errors.append(str(exc))
            destination.unlink(missing_ok=True)
            if attempt < self.retries and self.retry_delay:
                time.sleep(self.retry_delay)
        detail = errors[-1] if errors else "unknown download error"
        raise MinerDownloadError(
            f"Failed to download {label} from {url}: {detail}"
        )

    def _request_bytes(
        self,
        url: str,
        *,
        github_api: bool,
        gateway_api: bool = False,
        label: str,
    ) -> bytes:
        errors: list[str] = []
        for attempt in range(1, self.retries + 1):
            try:
                with self._open(
                    url,
                    github_api=github_api,
                    gateway_api=gateway_api,
                ) as response:
                    data = response.read()
                if isinstance(data, bytes) and data:
                    return data
                errors.append("response body is empty")
            except (HTTPError, URLError, TimeoutError, OSError) as exc:
                errors.append(str(exc))
            if attempt < self.retries and self.retry_delay:
                time.sleep(self.retry_delay)
        detail = errors[-1] if errors else "unknown request error"
        raise MinerDownloadError(f"Failed to fetch {label}: {detail}")

    def _open(
        self,
        url: str,
        *,
        github_api: bool = False,
        gateway_api: bool = False,
    ) -> Any:
        headers = {
            "User-Agent": "gost-thread",
            "Accept": "application/octet-stream",
        }
        if github_api:
            headers.update(
                {
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                }
            )
            if self.github_token:
                headers["Authorization"] = f"Bearer {self.github_token}"
        if gateway_api:
            gateway_url = self._required_gateway_url()
            if not url.startswith(f"{gateway_url}/api/v1/gateway/miners/"):
                raise MinerDownloadError(
                    f"Refusing to sign a non-gateway artifact URL: {url}"
                )
            node_id, signing_key = self._gateway_credentials()
            parsed = urlparse(url)
            target = parsed.path
            if parsed.query:
                target = f"{target}?{parsed.query}"
            signed = sign_request(
                secret=signing_key,
                method="GET",
                target=target,
                body=b"",
                node_id=node_id,
                user_identity=f"node:{node_id}",
            )
            headers.update(signed.headers)
        request = Request(url, headers=headers)
        opener = self._opener or urlopen
        return opener(request, timeout=self.timeout)

    def _required_gateway_url(self) -> str:
        if not self.gateway_url:
            raise MinerDownloadError(
                "GOST_THREAD_GATEWAY_URL is required for gateway downloads"
            )
        parsed = urlparse(self.gateway_url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise MinerDownloadError(
                "GOST_THREAD_GATEWAY_URL must be an http:// or https:// URL"
            )
        if parsed.username is not None or parsed.password is not None:
            raise MinerDownloadError(
                "GOST_THREAD_GATEWAY_URL must not contain credentials"
            )
        return self.gateway_url

    def _gateway_credentials(self) -> tuple[str, str]:
        if not self.node_id or not self.node_signing_key:
            raise MinerDownloadError(
                "gateway downloads require GOST_THREAD_NODE_ID and "
                "GOST_THREAD_NODE_SIGNING_KEY"
            )
        return self.node_id, self.node_signing_key

    def _read_release_metadata(self, workdir: Path) -> dict[str, str]:
        metadata_file = workdir / RELEASE_METADATA_FILE
        try:
            text = metadata_file.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except OSError as exc:
            raise MinerInstallError(
                f"Unable to read release metadata {metadata_file}: {exc}"
            ) from exc

        result: dict[str, str] = {}
        for line in text.splitlines():
            key, separator, value = line.partition("=")
            if not separator:
                continue
            value = value.strip()
            if len(value) >= 2 and value[0] == value[-1] == "'":
                value = value[1:-1].replace("'\\''", "'")
            result[key.strip()] = value
        return result

    def _artifact_from_directory(
        self,
        spec: MinerSpec,
        directory: Path,
    ) -> MinerArtifact:
        metadata_file = directory / ARTIFACT_METADATA_FILE
        try:
            raw = json.loads(metadata_file.read_text(encoding="utf-8"))
        except FileNotFoundError as exc:
            raise MinerAssetError(
                f"Miner artifact for {spec.miner_id} is not cached"
            ) from exc
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise MinerAssetError(
                f"Invalid artifact metadata for {spec.miner_id}: {exc}"
            ) from exc
        if not isinstance(raw, Mapping):
            raise MinerAssetError(
                f"Artifact metadata for {spec.miner_id} is not an object"
            )
        if raw.get("miner_id") != spec.miner_id:
            raise MinerAssetError(
                f"Artifact metadata does not belong to {spec.miner_id}"
            )
        release_tag = self._require_text(
            raw.get("release_tag"),
            "cached release tag",
        )
        asset_name = self._safe_filename(
            self._require_text(raw.get("asset_name"), "cached asset name")
        )
        digest = self._require_text(raw.get("sha256"), "cached SHA-256")
        if _SHA256_RE.fullmatch(digest) is None:
            raise MinerAssetError(
                f"Cached artifact metadata for {spec.miner_id} has invalid digest"
            )
        artifact_path = self.layout.safe_join(directory, asset_name)
        if not artifact_path.is_file():
            raise MinerAssetError(
                f"Cached artifact for {spec.miner_id} is missing"
            )
        actual = self._sha256_file(artifact_path)
        if actual != digest:
            raise MinerDigestError(
                f"Cached artifact SHA-256 mismatch for {spec.miner_id}: "
                f"expected {digest}, got {actual}"
            )
        return MinerArtifact(
            miner_id=spec.miner_id,
            release_tag=release_tag,
            asset_name=asset_name,
            digest=digest,
            path=artifact_path,
            size=artifact_path.stat().st_size,
        )

    @staticmethod
    def _write_artifact_metadata(
        directory: Path,
        metadata: Mapping[str, Any],
    ) -> None:
        metadata_file = directory / ARTIFACT_METADATA_FILE
        staged = directory / f".{ARTIFACT_METADATA_FILE}.{uuid.uuid4().hex}"
        try:
            staged.write_text(
                json.dumps(dict(metadata), sort_keys=True) + "\n",
                encoding="utf-8",
            )
            os.chmod(staged, 0o644)
            os.replace(staged, metadata_file)
        except OSError as exc:
            staged.unlink(missing_ok=True)
            raise MinerInstallError(
                f"Unable to write artifact metadata {metadata_file}: {exc}"
            ) from exc

    @staticmethod
    def _write_release_metadata(
        workdir: Path,
        *,
        source: str,
        release_tag: str,
        asset_name: str,
        digest: str,
        download_source: str = "",
    ) -> None:
        metadata_file = workdir / RELEASE_METADATA_FILE
        values = {
            "SOURCE": source,
            "RELEASE_TAG": release_tag,
            "ASSET_NAME": asset_name,
            "ASSET_DIGEST": digest,
            "DOWNLOAD_SOURCE": download_source,
        }
        lines = [
            f"{key}={BaseApiInstallMiners._shell_quote(value)}\n"
            for key, value in values.items()
        ]
        staged = workdir / f".{RELEASE_METADATA_FILE}.{uuid.uuid4().hex}"
        try:
            staged.write_text("".join(lines), encoding="utf-8")
            os.chmod(staged, 0o644)
            os.replace(staged, metadata_file)
        except OSError as exc:
            staged.unlink(missing_ok=True)
            raise MinerInstallError(
                f"Unable to write release metadata {metadata_file}: {exc}"
            ) from exc

    @staticmethod
    def _shell_quote(value: str) -> str:
        return "'" + value.replace("'", "'\\''") + "'"

    @staticmethod
    def _sha256_file(path: Path) -> str:
        hasher = hashlib.sha256()
        try:
            with path.open("rb") as source:
                for chunk in iter(lambda: source.read(DOWNLOAD_CHUNK_SIZE), b""):
                    hasher.update(chunk)
        except OSError as exc:
            raise MinerDigestError(
                f"Unable to hash downloaded asset {path}: {exc}"
            ) from exc
        return hasher.hexdigest()

    def _verify_digest(
        self,
        downloaded: Path,
        digest: str,
        *,
        miner_id: str,
    ) -> None:
        if not digest:
            return
        if not digest.startswith("sha256:"):
            raise MinerDigestError(
                f"Unsupported asset digest for {downloaded.name}: {digest}"
            )
        self._notify_progress(
            miner_id,
            MinerInstallPhase.VERIFYING,
            message="verifying SHA-256",
            downloaded_bytes=downloaded.stat().st_size,
        )
        expected = digest.removeprefix("sha256:")
        actual = self._sha256_file(downloaded)
        if not hmac.compare_digest(actual, expected):
            raise MinerDigestError(
                f"SHA-256 mismatch for {downloaded.name}: "
                f"expected {expected}, got {actual}"
            )

    def _notify_progress(
        self,
        miner_id: str,
        phase: MinerInstallPhase,
        *,
        message: str = "",
        downloaded_bytes: int = 0,
        total_bytes: int | None = None,
        attempt: int = 1,
    ) -> None:
        callback = self._progress_callback
        if callback is None:
            return
        callback(
            MinerInstallProgress(
                miner_id=miner_id,
                phase=phase,
                message=message,
                downloaded_bytes=downloaded_bytes,
                total_bytes=total_bytes,
                attempt=attempt,
            )
        )

    @staticmethod
    def _response_content_length(response: Any) -> int | None:
        headers = getattr(response, "headers", None)
        if headers is None:
            return None
        value = headers.get("Content-Length")
        if value is None:
            return None
        try:
            length = int(value)
        except (TypeError, ValueError):
            return None
        return length if length >= 0 else None

    @staticmethod
    def _is_executable(path: Path) -> bool:
        return path.is_file() and os.access(path, os.X_OK)

    @staticmethod
    def _require_text(value: object, label: str) -> str:
        if not isinstance(value, str) or not value.strip():
            raise MinerAssetError(f"Missing {label}")
        return value

    @staticmethod
    def _asset_name_from_url(url: str) -> str:
        name = Path(urlparse(url).path).name
        return BaseApiInstallMiners._safe_filename(name or "download")

    @staticmethod
    def _safe_filename(value: str) -> str:
        name = Path(value).name
        if (
            not name
            or name in {".", ".."}
            or name != value
            or "/" in value
            or "\\" in value
        ):
            raise MinerAssetError(f"Invalid asset filename: {value!r}")
        return name


def install_miner(
    miner_id: str,
    *,
    update: bool = False,
    layout: PathLayout | None = None,
    asset_name: str | None = None,
    github_token: str | None = None,
    download_source: MinerDownloadSource | str | None = None,
    gateway_url: str | None = None,
    node_id: str | None = None,
    node_signing_key: str | None = None,
) -> MinerInstallResult:
    """Install one miner using the user-data installation layout."""

    installer = BaseApiInstallMiners(
        layout=layout,
        github_token=github_token,
        download_source=download_source,
        gateway_url=gateway_url,
        node_id=node_id,
        node_signing_key=node_signing_key,
    )
    return installer.install_miner(
        miner_id,
        update=update,
        asset_name=asset_name,
    )


def install_miners(
    miner_ids: Sequence[str] | None = None,
    *,
    update: bool = False,
    layout: PathLayout | None = None,
    github_token: str | None = None,
    download_source: MinerDownloadSource | str | None = None,
    gateway_url: str | None = None,
    node_id: str | None = None,
    node_signing_key: str | None = None,
) -> tuple[MinerInstallResult, ...]:
    """Install or update several miners under the user-data miners directory."""

    installer = BaseApiInstallMiners(
        layout=layout,
        github_token=github_token,
        download_source=download_source,
        gateway_url=gateway_url,
        node_id=node_id,
        node_signing_key=node_signing_key,
    )
    return installer.install_miners(miner_ids, update=update)


def get_miner_path(
    miner_id: str,
    *,
    layout: PathLayout | None = None,
    require_installed: bool = True,
) -> Path:
    """Return the executable path for a registered miner."""

    return BaseApiInstallMiners(layout=layout).get_miner_path(
        miner_id,
        require_installed=require_installed,
    )


def get_miner_path_info(
    miner_id: str,
    *,
    layout: PathLayout | None = None,
) -> dict[str, Any]:
    """Return executable path and installation state as JSON-safe data."""

    return BaseApiInstallMiners(layout=layout).get_miner_path_info(miner_id)
