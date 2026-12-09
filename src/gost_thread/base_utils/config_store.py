"""TOML configuration storage with explicitly injected paths."""

from __future__ import annotations

import os
import tempfile
import tomllib
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

import tomli_w

CONFIG_FILE_MODE: Final = 0o600
BACKUP_DIRECTORY_MODE: Final = 0o700

ConfigDocument = dict[str, Any]


class ConfigUpdateError(RuntimeError):
    """Base error for configuration storage and update operations."""


class ConfigStoreError(ConfigUpdateError):
    """Base error for configuration file storage operations."""


class ConfigFileNotFoundError(ConfigStoreError):
    """Raised when the configuration file is absent."""


class ConfigParseError(ConfigStoreError):
    """Raised when an existing configuration is not valid TOML."""


class ConfigStore:
    """Read, back up, and atomically write one explicitly located TOML file."""

    def __init__(
        self,
        *,
        config_file: Path,
        backup_dir: Path,
        file_mode: int = CONFIG_FILE_MODE,
    ) -> None:
        if (
            isinstance(file_mode, bool)
            or not isinstance(file_mode, int)
            or not 0 <= file_mode <= 0o777
        ):
            raise ValueError("file_mode must be an integer from 0o000 to 0o777")
        self.config_file = Path(config_file)
        self.backup_dir = Path(backup_dir)
        self.file_mode = file_mode

    def exists(self) -> bool:
        """Return whether the configured file exists."""

        return self.config_file.exists()

    def read(self) -> ConfigDocument:
        """Read the configured TOML file without modifying it."""

        path = self.config_file
        try:
            raw = path.read_bytes()
        except FileNotFoundError as exc:
            raise ConfigFileNotFoundError(
                f"Configuration file not found: {path}"
            ) from exc
        except OSError as exc:
            raise ConfigStoreError(
                f"Unable to read configuration file {path}: {exc}"
            ) from exc

        try:
            return tomllib.loads(raw.decode("utf-8"))
        except UnicodeDecodeError as exc:
            raise ConfigParseError(
                f"Configuration file is not valid UTF-8: {path}"
            ) from exc
        except tomllib.TOMLDecodeError as exc:
            raise ConfigParseError(
                f"Invalid TOML in configuration file {path}: {exc}"
            ) from exc

    def write(self, document: ConfigDocument) -> None:
        """Atomically replace the configured file with a TOML document."""

        destination = self.config_file
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            serialized = tomli_w.dumps(document)
        except (TypeError, ValueError) as exc:
            raise ConfigStoreError(
                f"Unable to serialize configuration for {destination}: {exc}"
            ) from exc

        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                dir=destination.parent,
                prefix=f".{destination.name}.",
                suffix=".tmp",
                delete=False,
            ) as temporary:
                temporary_path = Path(temporary.name)
                temporary.write(serialized)
                temporary.flush()
                os.fsync(temporary.fileno())
                os.fchmod(temporary.fileno(), self.file_mode)
            os.replace(temporary_path, destination)
            self._fsync_directory(destination.parent)
        except OSError as exc:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
            raise ConfigStoreError(
                f"Unable to write configuration file {destination}: {exc}"
            ) from exc

    def backup(self) -> Path:
        """Create a uniquely named backup of the configured file."""

        source = self.config_file
        self.backup_dir.mkdir(
            parents=True,
            exist_ok=True,
            mode=BACKUP_DIRECTORY_MODE,
        )
        timestamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%S.%fZ")
        stem = f"{source.name}.{timestamp}"
        try:
            data = source.read_bytes()
        except OSError as exc:
            raise ConfigStoreError(
                f"Unable to back up configuration file {source}: {exc}"
            ) from exc

        for attempt in range(100):
            suffix = "" if attempt == 0 else f".{attempt}"
            backup = self.backup_dir / f"{stem}{suffix}.bak"
            try:
                descriptor = os.open(
                    backup,
                    os.O_WRONLY | os.O_CREAT | os.O_EXCL,
                    CONFIG_FILE_MODE,
                )
                break
            except FileExistsError:
                continue
            except OSError as exc:
                raise ConfigStoreError(
                    f"Unable to back up configuration file {source}: {exc}"
                ) from exc
        else:
            raise ConfigStoreError(
                f"Unable to allocate a unique backup path for {source}"
            )

        try:
            with os.fdopen(descriptor, "wb") as backup_file:
                backup_file.write(data)
                backup_file.flush()
                os.fsync(backup_file.fileno())
        except OSError as exc:
            backup.unlink(missing_ok=True)
            raise ConfigStoreError(
                f"Unable to back up configuration file {source}: {exc}"
            ) from exc
        return backup

    @staticmethod
    def _fsync_directory(directory: Path) -> None:
        if not hasattr(os, "O_DIRECTORY"):
            return
        try:
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
        except OSError:
            return
        try:
            os.fsync(descriptor)
        except OSError:
            pass
        finally:
            os.close(descriptor)
