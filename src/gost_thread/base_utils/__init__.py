"""Shared path and configuration utilities."""

from .config_store import (
    CONFIG_FILE_MODE,
    ConfigFileNotFoundError,
    ConfigParseError,
    ConfigStore,
    ConfigUpdateError,
)
from .config_update import (
    APP_CONFIG_VERSION,
    ConfigMigrationError,
    ConfigUpdateResult,
    ConfigUpdater,
    InvalidConfigVersionError,
    MigrationStep,
    MissingMigrationError,
    NewerConfigVersionError,
    UpdateStatus,
    migrate_user_config,
)
from .paths import (
    APP_NAME,
    AppScope,
    DirectoryKind,
    FileKind,
    InvalidPathError,
    PathLayout,
    PathLayoutError,
    PathOutsideRootError,
)

__all__ = [
    "APP_CONFIG_VERSION",
    "APP_NAME",
    "AppScope",
    "CONFIG_FILE_MODE",
    "ConfigFileNotFoundError",
    "ConfigMigrationError",
    "ConfigParseError",
    "ConfigStore",
    "ConfigUpdateError",
    "ConfigUpdateResult",
    "ConfigUpdater",
    "DirectoryKind",
    "FileKind",
    "InvalidConfigVersionError",
    "InvalidPathError",
    "MigrationStep",
    "MissingMigrationError",
    "NewerConfigVersionError",
    "PathLayout",
    "PathLayoutError",
    "PathOutsideRootError",
    "UpdateStatus",
    "migrate_user_config",
]
