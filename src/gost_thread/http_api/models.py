"""Pydantic request and response models for the HTTP API."""

from __future__ import annotations

import re
from enum import StrEnum
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator

from gost_thread.base_apis.baseapi_install_gost import GostRole

_IDENTIFIER_RE = re.compile(r"^[A-Za-z0-9_-]+$")


class MinerBatchRequest(BaseModel):
    """Install or update selected miners."""

    miner_ids: list[str] | None = Field(
        default=None,
        description="Miner IDs; null or omitted selects every registered miner.",
    )
    update: bool = False

    @field_validator("miner_ids")
    @classmethod
    def validate_miner_ids(cls, value: list[str] | None) -> list[str] | None:
        if value is None:
            return None
        if not value:
            raise ValueError("miner_ids must not be empty")
        for miner_id in value:
            if _IDENTIFIER_RE.fullmatch(miner_id) is None:
                raise ValueError(f"invalid miner ID: {miner_id!r}")
        return value


class MinerLifecycleRequest(BaseModel):
    """Optional profile change applied before start or restart."""

    pool: str | None = None
    miner: str | None = None
    miner_args: list[str] = Field(default_factory=list)

    @field_validator("pool", "miner")
    @classmethod
    def validate_identifier(cls, value: str | None) -> str | None:
        if value is not None and _IDENTIFIER_RE.fullmatch(value) is None:
            raise ValueError(f"invalid identifier: {value!r}")
        return value

    @model_validator(mode="after")
    def validate_profile_options(self) -> MinerLifecycleRequest:
        if self.pool is None and (self.miner is not None or self.miner_args):
            raise ValueError(
                "pool is required when miner or miner_args is provided"
            )
        return self


class ProfileActivationRequest(BaseModel):
    """Activate one profile with optional miner selection."""

    miner: str | None = None
    miner_args: list[str] = Field(default_factory=list)
    restart_services: bool | None = None

    @field_validator("miner")
    @classmethod
    def validate_miner(cls, value: str | None) -> str | None:
        if value is not None and _IDENTIFIER_RE.fullmatch(value) is None:
            raise ValueError(f"invalid miner ID: {value!r}")
        return value


class ServiceInstallRequest(BaseModel):
    """Install GOST configuration and systemd units."""

    role: GostRole = GostRole.BOTH
    no_systemd: bool = False


class ServiceActionName(StrEnum):
    START = "start"
    STOP = "stop"
    RESTART = "restart"


class EnrollmentCodeRequest(BaseModel):
    """Lifetime of a one-time node enrollment code."""

    lifetime_seconds: int = Field(default=600, ge=60, le=3600)


class NodeEnrollmentRequest(BaseModel):
    """Claim a gateway node with a short-lived enrollment code."""

    code: str = Field(min_length=16, max_length=256)
    name: str = Field(min_length=1, max_length=128)
    endpoint: str = Field(min_length=1, max_length=2048)

    @field_validator("code", "name", "endpoint")
    @classmethod
    def strip_required_text(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("value must not be empty")
        return stripped


class ApiError(BaseModel):
    type: str
    message: str
    details: Any | None = None


class ApiEnvelope(BaseModel):
    ok: bool
    data: Any | None = None
    error: ApiError | None = None
    request_id: str
