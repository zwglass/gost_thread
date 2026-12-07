"""Versioned configuration migration and default-value updates.

All file access is delegated to an injected :class:`ConfigStore`.  This module
does not resolve, create, read, or write configuration paths itself.
"""

from __future__ import annotations

import copy
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import date, time
from enum import StrEnum
from pathlib import Path
from typing import Any, Final

from .config_store import (
    ConfigDocument,
    ConfigFileNotFoundError,
    ConfigStore,
    ConfigUpdateError,
)

APP_CONFIG_VERSION: Final = 1
CONFIG_VERSION_KEY: Final = "schema_version"

ConfigMigration = Callable[[ConfigDocument], Mapping[str, Any]]


class InvalidConfigVersionError(ConfigUpdateError):
    """Raised when ``schema_version`` is missing or malformed."""


class NewerConfigVersionError(ConfigUpdateError):
    """Raised instead of downgrading a config from a newer application."""


class MissingMigrationError(ConfigUpdateError):
    """Raised when no migration is registered for a required version step."""


class ConfigMigrationError(ConfigUpdateError):
    """Raised when a registered migration fails."""


class UpdateStatus(StrEnum):
    """Outcome of a configuration update."""

    CREATED = "created"
    UPDATED = "updated"
    MIGRATED = "migrated"
    UNCHANGED = "unchanged"


@dataclass(frozen=True, slots=True)
class MigrationStep:
    """Transform a config document from one schema version to the next."""

    function: ConfigMigration
    description: str = ""


@dataclass(frozen=True, slots=True)
class ConfigUpdateResult:
    """Summary of a prepared or persisted user config update."""

    status: UpdateStatus
    config_file: Path
    previous_version: int
    current_version: int
    added_paths: tuple[str, ...]
    applied_migrations: tuple[str, ...]
    backup_file: Path | None
    dry_run: bool
    document: ConfigDocument = field(repr=False)

    @property
    def changed(self) -> bool:
        return self.status is not UpdateStatus.UNCHANGED

    def summary(self) -> dict[str, Any]:
        """Return a log-safe summary without configuration values."""

        return {
            "status": self.status.value,
            "config_file": str(self.config_file),
            "previous_version": self.previous_version,
            "current_version": self.current_version,
            "added_paths": list(self.added_paths),
            "applied_migrations": list(self.applied_migrations),
            "backup_file": str(self.backup_file) if self.backup_file else None,
            "dry_run": self.dry_run,
        }


class ConfigUpdater:
    """Migrate one configuration document through an injected store."""

    def __init__(
        self,
        store: ConfigStore,
        defaults: Mapping[str, Any],
        *,
        target_version: int = APP_CONFIG_VERSION,
        migrations: Mapping[int, MigrationStep | ConfigMigration] | None = None,
        version_key: str = CONFIG_VERSION_KEY,
    ) -> None:
        if (
            isinstance(target_version, bool)
            or not isinstance(target_version, int)
            or target_version < 1
        ):
            raise InvalidConfigVersionError(
                f"target_version must be a positive integer: {target_version!r}"
            )
        if not version_key or "." in version_key:
            raise InvalidConfigVersionError(
                f"version_key must be one non-empty TOML key: {version_key!r}"
            )

        self.store = store
        self.defaults = _copy_document(defaults, "defaults")
        self.target_version = target_version
        self.version_key = version_key
        default_version = self.defaults.get(self.version_key, target_version)
        if default_version != target_version:
            raise InvalidConfigVersionError(
                f"defaults {self.version_key} must equal target_version "
                f"{target_version}: {default_version!r}"
            )
        self._migrations = {
            _validate_source_version(source): (
                step if isinstance(step, MigrationStep) else MigrationStep(step)
            )
            for source, step in (migrations or {}).items()
        }

    def update(
        self,
        *,
        create_if_missing: bool = True,
        dry_run: bool = False,
    ) -> ConfigUpdateResult:
        """Migrate and persist the configuration when its content changes."""

        exists = self.store.exists()
        if not exists and not create_if_missing:
            raise ConfigFileNotFoundError(
                f"Configuration file not found: {self.store.config_file}"
            )

        original = self.store.read() if exists else {}
        previous_version = self._read_version(original)
        if previous_version > self.target_version:
            raise NewerConfigVersionError(
                f"Configuration schema {previous_version} in "
                f"{self.store.config_file} is newer than supported schema "
                f"{self.target_version}"
            )

        document = copy.deepcopy(original)
        applied_migrations: list[str] = []
        version = previous_version
        while version < self.target_version:
            step = self._migrations.get(version)
            if step is None:
                raise MissingMigrationError(
                    f"No migration registered from schema {version} "
                    f"to {version + 1} for {self.store.config_file}"
                )
            try:
                migrated = step.function(copy.deepcopy(document))
            except Exception as exc:
                label = step.description or f"schema {version} to {version + 1}"
                raise ConfigMigrationError(
                    f"Configuration migration failed ({label}): {exc}"
                ) from exc
            if not isinstance(migrated, Mapping):
                raise ConfigMigrationError(
                    f"Migration from schema {version} must return a mapping"
                )
            document = _copy_document(
                migrated,
                f"migration from schema {version}",
            )
            version += 1
            document[self.version_key] = version
            applied_migrations.append(
                step.description or f"schema {version - 1} to {version}"
            )

        document, added_paths = _merge_defaults(document, self.defaults)
        document[self.version_key] = self.target_version
        changed = document != original

        if not changed:
            status = UpdateStatus.UNCHANGED
        elif not exists:
            status = UpdateStatus.CREATED
        elif applied_migrations:
            status = UpdateStatus.MIGRATED
        else:
            status = UpdateStatus.UPDATED

        backup_file: Path | None = None
        if changed and not dry_run:
            if exists:
                backup_file = self.store.backup()
            self.store.write(document)

        return ConfigUpdateResult(
            status=status,
            config_file=self.store.config_file,
            previous_version=previous_version,
            current_version=self.target_version,
            added_paths=tuple(sorted(added_paths)),
            applied_migrations=tuple(applied_migrations),
            backup_file=backup_file,
            dry_run=dry_run,
            document=document,
        )

    def _read_version(self, document: ConfigDocument) -> int:
        value = document.get(self.version_key, 1)
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise InvalidConfigVersionError(
                f"{self.version_key} must be a positive integer in "
                f"{self.store.config_file}: {value!r}"
            )
        return value


def migrate_user_config(
    store: ConfigStore,
    defaults: Mapping[str, Any],
    *,
    target_version: int = APP_CONFIG_VERSION,
    migrations: Mapping[int, MigrationStep | ConfigMigration] | None = None,
    create_if_missing: bool = True,
    dry_run: bool = False,
) -> ConfigUpdateResult:
    """Migrate the configuration through an explicitly configured store."""

    updater = ConfigUpdater(
        store,
        defaults,
        target_version=target_version,
        migrations=migrations,
    )
    return updater.update(
        create_if_missing=create_if_missing,
        dry_run=dry_run,
    )


def _merge_defaults(
    document: ConfigDocument,
    defaults: Mapping[str, Any],
    *,
    prefix: tuple[str, ...] = (),
) -> tuple[ConfigDocument, list[str]]:
    merged = copy.deepcopy(document)
    added_paths: list[str] = []

    for key, default_value in defaults.items():
        path = prefix + (key,)
        if key not in merged:
            merged[key] = copy.deepcopy(default_value)
            added_paths.extend(_default_leaf_paths(default_value, path))
            continue

        current_value = merged[key]
        if isinstance(current_value, dict) and isinstance(default_value, Mapping):
            child, child_paths = _merge_defaults(
                current_value,
                default_value,
                prefix=path,
            )
            merged[key] = child
            added_paths.extend(child_paths)

    return merged, added_paths


def _default_leaf_paths(
    value: Any,
    path: tuple[str, ...],
) -> list[str]:
    if isinstance(value, Mapping) and value:
        paths: list[str] = []
        for key, child in value.items():
            if not isinstance(key, str):
                raise ConfigUpdateError("defaults contain a non-string TOML key")
            paths.extend(_default_leaf_paths(child, path + (key,)))
        return paths
    return [".".join(path)]


def _copy_document(
    value: Mapping[str, Any],
    label: str,
) -> ConfigDocument:
    if not isinstance(value, Mapping):
        raise ConfigUpdateError(f"{label} must be a mapping")
    document = copy.deepcopy(dict(value))
    _validate_toml_document(document, label)
    return document


def _validate_toml_document(
    document: ConfigDocument,
    label: str,
    *,
    prefix: tuple[str, ...] = (),
) -> None:
    for key, value in document.items():
        if not isinstance(key, str):
            raise ConfigUpdateError(f"{label} contains a non-string TOML key")
        _validate_toml_value(value, label, prefix + (key,))


def _validate_toml_value(
    value: Any,
    label: str,
    path: tuple[str, ...],
) -> None:
    if isinstance(value, Mapping):
        _validate_toml_document(
            dict(value),
            label,
            prefix=path,
        )
        return
    if isinstance(value, list):
        for index, item in enumerate(value):
            _validate_toml_value(item, label, path + (str(index),))
        return
    if isinstance(value, (str, int, float, bool, date, time)):
        return
    raise ConfigUpdateError(
        f"{label} contains unsupported TOML value at {'.'.join(path)}: "
        f"{type(value).__name__}"
    )


def _validate_source_version(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise InvalidConfigVersionError(
            f"Migration source versions must be positive integers: {value!r}"
        )
    return value
