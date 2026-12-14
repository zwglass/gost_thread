"""Resolve configuration scopes and delegate file updates."""

from __future__ import annotations

from collections.abc import Mapping
from pathlib import Path
from typing import Any

from gost_thread.base_utils.config_update import (
    ConfigFileCopier,
    ConfigMigration,
    ConfigMutation,
    ConfigUpdateResult,
    MigrationStep,
    update as update_config_files,
)
from gost_thread.base_utils.paths import AppScope, PathLayout
from gost_thread.config.model import migrate_app_document_v1_to_v2


def update_config(
    layout: PathLayout | None = None,
    *,
    project_config: str | Path | None = None,
    target_config: str | Path | None = None,
    target_layout: PathLayout | None = None,
    root_layout: PathLayout | None = None,
    user_layout: PathLayout | None = None,
    defaults: Mapping[str, Any] | None = None,
    migrations: Mapping[int, MigrationStep | ConfigMigration] | None = None,
    target_version: int | None = None,
    mutation: ConfigMutation | None = None,
    copy_file: ConfigFileCopier | None = None,
    create_if_missing: bool = False,
    dry_run: bool = False,
) -> ConfigUpdateResult | None:
    """Update project config and copy it to the selected runtime scope."""

    current = layout or PathLayout.current()
    target = target_layout or current
    if root_layout is None:
        root_layout = (
            target
            if target.scope is AppScope.SYSTEM
            else PathLayout.system()
        )
    if user_layout is None:
        user_layout = (
            target
            if target.scope is AppScope.USER
            else PathLayout(scope=AppScope.USER)
        )
    root_config = root_layout.config_file
    user_config = user_layout.config_file
    if target_layout is None:
        if target.scope is AppScope.SYSTEM:
            root_config = current.config_file
        else:
            user_config = current.config_file
    if target_config is not None:
        if target.scope is AppScope.SYSTEM:
            root_config = Path(target_config)
        else:
            user_config = Path(target_config)
    selected_project_config = (
        project_config_path(current)
        if project_config is None
        else Path(project_config)
    )
    if not selected_project_config.is_file():
        selected_project_config = current.config_file
    selected_migrations = migrations
    if selected_migrations is None:
        selected_migrations = {
            1: MigrationStep(
                migrate_app_document_v1_to_v2,
                "migrate API role fields to api.node/api.gateway",
            )
        }

    return update_config_files(
        project_config=selected_project_config,
        root_config=root_config,
        user_config=user_config,
        target="root" if target.scope is AppScope.SYSTEM else "user",
        defaults=defaults,
        migrations=selected_migrations,
        target_version=target_version,
        mutation=mutation,
        backup_dir=current.backups_dir,
        copy_file=copy_file,
        create_if_missing=create_if_missing,
        dry_run=dry_run,
    )


def project_config_path(layout: PathLayout) -> Path:
    """Return the project source path used by the update API."""

    return layout.config_template_dir / "config.toml"
