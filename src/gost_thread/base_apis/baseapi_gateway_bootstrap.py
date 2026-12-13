"""Prepare a gateway's shared enrollment key for a configuration update."""

from __future__ import annotations

import copy
import secrets
from collections.abc import Callable
from typing import Any

from gost_thread.base_utils.config_store import ConfigDocument
from gost_thread.config import ConfigValidationError

DEFAULT_ENROLLMENT_CODE_BYTES = 32


def ensure_gateway_enrollment_code(
    document: ConfigDocument,
    *,
    generate: Callable[[int], str] = secrets.token_urlsafe,
) -> ConfigDocument:
    """Return a document with a valid shared enrollment key."""

    api = document.get("api")
    if not isinstance(api, dict) or api.get("role") != "gateway":
        raise ConfigValidationError(
            "gateway enrollment key can only be prepared for role=gateway"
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
        return document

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
    return updated
