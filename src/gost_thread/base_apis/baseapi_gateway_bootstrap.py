"""Bootstrap a gateway's shared enrollment key in its TOML configuration."""

from __future__ import annotations

import copy
import secrets
from collections.abc import Callable
from pathlib import Path
from typing import Any

from gost_thread.base_utils.config_store import ConfigStore
from gost_thread.config import ConfigValidationError

DEFAULT_ENROLLMENT_CODE_BYTES = 32


def ensure_gateway_enrollment_code(
    *,
    config_file: str | Path,
    backup_dir: str | Path,
    generate: Callable[[int], str] = secrets.token_urlsafe,
) -> tuple[str, bool]:
    """Return the configured shared key, generating and persisting one if empty."""

    store = ConfigStore(
        config_file=Path(config_file),
        backup_dir=Path(backup_dir),
    )
    document = store.read()
    api = document.get("api")
    if not isinstance(api, dict) or api.get("role") != "gateway":
        raise ConfigValidationError(
            "gateway enrollment key can only be bootstrapped for role=gateway"
        )
    gateway = api.get("gateway")
    if not isinstance(gateway, dict):
        raise ConfigValidationError(
            "config.toml must contain [api.gateway] for gateway role"
        )
    existing = gateway.get("enrollment_code")
    if isinstance(existing, str) and existing.strip():
        selected = existing.strip()
        if len(selected) < 32:
            raise ConfigValidationError(
                "api.gateway.enrollment_code must contain at least 32 characters"
            )
        return selected, False

    generated = generate(DEFAULT_ENROLLMENT_CODE_BYTES).strip()
    if len(generated) < 32:
        raise ConfigValidationError(
            "generated gateway enrollment key must contain at least 32 characters"
        )
    updated: dict[str, Any] = copy.deepcopy(document)
    updated_api = updated.get("api")
    if not isinstance(updated_api, dict):
        raise ConfigValidationError("config.toml is missing [api]")
    updated_gateway = updated_api.get("gateway")
    if not isinstance(updated_gateway, dict):
        raise ConfigValidationError("config.toml is missing [api.gateway]")
    updated_gateway["enrollment_code"] = generated
    store.backup()
    store.write(updated)
    return generated, True
