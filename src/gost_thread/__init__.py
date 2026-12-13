"""GOST Thread package."""

from __future__ import annotations

from collections.abc import Sequence

from .base_utils.config_store import (
    CONFIG_FILE_MODE,
    ConfigFileNotFoundError,
    ConfigParseError,
    ConfigStore,
    ConfigUpdateError,
)
from .base_utils.config_update import (
    APP_CONFIG_VERSION,
    ConfigMigrationError,
    ConfigUpdateResult,
    ConfigUpdater,
    InvalidConfigVersionError,
    MigrationStep,
    MissingMigrationError,
    NewerConfigVersionError,
    UpdateStatus,
    atomic_copy_file,
    migrate_user_config,
    update,
)
from .base_utils.paths import (
    APP_NAME,
    AppScope,
    DirectoryKind,
    FileKind,
    PathLayout,
    PathLayoutError,
)

__version__ = "0.1.0"

__all__ = [
    "__version__",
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
    "MigrationStep",
    "MissingMigrationError",
    "NewerConfigVersionError",
    "PathLayout",
    "PathLayoutError",
    "UpdateStatus",
    "atomic_copy_file",
    "migrate_user_config",
    "update",
]


def main(argv: Sequence[str] | None = None) -> int:
    """Delegate the package entry point to the local CLI."""

    from .cli import main as cli_main

    return cli_main(argv)
