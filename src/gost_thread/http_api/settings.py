"""Configuration for the GOST Thread HTTP API process."""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Final

from gost_thread.base_utils.paths import AppScope, PathLayout
from gost_thread.config import APIConfig, NodeAuthConfig

DEFAULT_CONFIG_DIR: Final = Path("/etc/gost-thread")
DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8765
DEFAULT_API_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_CORS_ORIGINS: Final = ("*",)
DEFAULT_OIDC_ALGORITHMS: Final = ("RS256",)
DEFAULT_SIGNATURE_MAX_AGE_SECONDS: Final = 60.0


class APIRole(StrEnum):
    """Deployment role for one HTTP API process."""

    STANDALONE = "standalone"
    NODE = "node"
    GATEWAY = "gateway"


def _absolute_path(value: str | os.PathLike[str]) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = Path.cwd() / path
    return path.resolve(strict=False)


def _default_project_dir(environment: Mapping[str, str]) -> Path:
    configured = environment.get("GOST_THREAD_PROJECT_DIR")
    if configured:
        return _absolute_path(configured)

    candidates = [
        Path.cwd(),
        Path(__file__).resolve().parents[3],
        *Path.cwd().resolve().parents,
    ]
    for candidate in candidates:
        if (
            (candidate / "configs").is_dir()
            and (candidate / "systemd").is_dir()
        ):
            return candidate
    return Path(__file__).resolve().parents[3]


def _default_config_dir(
    project_dir: Path,
    environment: Mapping[str, str],
) -> Path:
    configured = environment.get("GOST_THREAD_CONFIG_DIR")
    if configured:
        return _absolute_path(configured)
    if (project_dir / ".git").exists() and (project_dir / "configs").is_dir():
        return project_dir / "configs"
    return DEFAULT_CONFIG_DIR


def _normalize_cors_origins(
    origins: str | Sequence[str],
) -> tuple[str, ...]:
    candidates = origins.split(",") if isinstance(origins, str) else origins
    normalized: list[str] = []
    for candidate in candidates:
        origin = candidate.strip().rstrip("/")
        if origin and origin not in normalized:
            normalized.append(origin)
    if "*" in normalized and len(normalized) > 1:
        raise ValueError(
            "GOST_THREAD_CORS_ORIGINS cannot combine '*' with explicit origins"
        )
    return tuple(normalized)


def _normalize_list(
    values: str | Sequence[str],
) -> tuple[str, ...]:
    candidates = values.split(",") if isinstance(values, str) else values
    return tuple(
        dict.fromkeys(
            candidate.strip()
            for candidate in candidates
            if candidate.strip()
        )
    )


def _normalize_source_networks(
    values: str | Sequence[str],
) -> tuple[str, ...]:
    normalized: list[str] = []
    for candidate in _normalize_list(values):
        try:
            if "/" in candidate:
                value = str(
                    ipaddress.ip_network(candidate, strict=False)
                )
            else:
                value = str(ipaddress.ip_address(candidate))
        except ValueError as exc:
            raise ValueError(
                f"invalid gateway source IP or CIDR: {candidate!r}"
            ) from exc
        if value not in normalized:
            normalized.append(value)
    return tuple(normalized)


@dataclass(frozen=True, slots=True)
class APISettings:
    """Runtime settings shared by all HTTP API requests."""

    config_dir: Path
    project_dir: Path
    systemd_dir: Path | None = None
    miners_dir: Path | None = None
    scope: AppScope | None = None
    systemctl_command: str | None = None
    use_sudo: bool | None = None
    api_token: str | None = None
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    role: APIRole = APIRole.STANDALONE
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_algorithms: tuple[str, ...] = DEFAULT_OIDC_ALGORITHMS
    oidc_roles_claim: str = "groups"
    oidc_required_role: str | None = None
    oidc_required_roles: tuple[str, ...] = ()
    oidc_authorized_party: str | None = None
    gateway_url: str | None = None
    gateway_enrollment_code: str | None = None
    gateway_advertised_endpoint: str | None = None
    gateway_status_poll_seconds: float = 10.0
    gateway_db: Path | None = None
    gateway_signing_key: str | None = None
    gateway_allowed_node_hosts: tuple[str, ...] = ()
    gateway_allowed_sources: tuple[str, ...] = ()
    gateway_allow_node_http: bool = False
    node_id: str | None = None
    node_signing_key: str | None = None
    signature_max_age: float = DEFAULT_SIGNATURE_MAX_AGE_SECONDS
    timeout: float = DEFAULT_API_TIMEOUT_SECONDS

    def __post_init__(self) -> None:
        if self.timeout <= 0:
            raise ValueError("timeout must be greater than zero")
        if self.gateway_status_poll_seconds <= 0:
            raise ValueError(
                "gateway_status_poll_seconds must be greater than zero"
            )
        if self.signature_max_age <= 0:
            raise ValueError("signature_max_age must be greater than zero")
        if self.api_token is not None and not self.api_token:
            object.__setattr__(self, "api_token", None)
        role = (
            self.role
            if isinstance(self.role, APIRole)
            else APIRole(str(self.role).strip().lower())
        )
        object.__setattr__(self, "role", role)
        object.__setattr__(
            self,
            "cors_origins",
            _normalize_cors_origins(self.cors_origins),
        )
        object.__setattr__(
            self,
            "oidc_algorithms",
            tuple(
                dict.fromkeys(
                    algorithm.upper()
                    for algorithm in _normalize_list(
                        self.oidc_algorithms
                    )
                )
            ),
        )
        object.__setattr__(
            self,
            "gateway_allowed_node_hosts",
            tuple(
                host.lower()
                for host in _normalize_list(
                    self.gateway_allowed_node_hosts
                )
            ),
        )
        object.__setattr__(
            self,
            "gateway_allowed_sources",
            _normalize_source_networks(
                self.gateway_allowed_sources
            ),
        )
        if self.oidc_issuer is not None:
            object.__setattr__(
                self,
                "oidc_issuer",
                self.oidc_issuer.strip().rstrip("/") or None,
            )
        if self.oidc_audience is not None:
            object.__setattr__(
                self,
                "oidc_audience",
                self.oidc_audience.strip() or None,
            )
        if self.oidc_jwks_url is not None:
            object.__setattr__(
                self,
                "oidc_jwks_url",
                self.oidc_jwks_url.strip() or None,
            )
        selected_roles_claim = self.oidc_roles_claim.strip()
        if not selected_roles_claim:
            raise ValueError("oidc_roles_claim must not be empty")
        object.__setattr__(self, "oidc_roles_claim", selected_roles_claim)
        if self.oidc_required_role is not None:
            object.__setattr__(
                self,
                "oidc_required_role",
                self.oidc_required_role.strip() or None,
            )
        required_roles: list[str] = []
        if self.oidc_required_role:
            required_roles.append(self.oidc_required_role)
        required_roles.extend(self.oidc_required_roles)
        object.__setattr__(
            self,
            "oidc_required_roles",
            tuple(dict.fromkeys(required_roles)),
        )
        if self.oidc_authorized_party is not None:
            object.__setattr__(
                self,
                "oidc_authorized_party",
                self.oidc_authorized_party.strip() or None,
            )
        if self.gateway_url is not None:
            object.__setattr__(
                self,
                "gateway_url",
                self.gateway_url.strip().rstrip("/") or None,
            )
        if self.gateway_enrollment_code is not None:
            object.__setattr__(
                self,
                "gateway_enrollment_code",
                self.gateway_enrollment_code.strip() or None,
            )
        if self.gateway_advertised_endpoint is not None:
            object.__setattr__(
                self,
                "gateway_advertised_endpoint",
                self.gateway_advertised_endpoint.strip().rstrip("/") or None,
            )
        if self.node_id is not None:
            object.__setattr__(
                self,
                "node_id",
                self.node_id.strip() or None,
            )
        if role is APIRole.GATEWAY and self.gateway_db is None:
            object.__setattr__(
                self,
                "gateway_db",
                PathLayout(
                    scope=self.scope or AppScope.USER,
                    config_dir=self.config_dir,
                ).gateway_db,
            )

    @classmethod
    def from_environment(
        cls,
        *,
        environ: Mapping[str, str] | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
        miners_dir: str | os.PathLike[str] | None = None,
        scope: AppScope | str | None = None,
        systemctl_command: str | None = None,
        use_sudo: bool | None = None,
        cors_origins: str | Sequence[str] | None = None,
        role: APIRole | str | None = None,
        timeout: float = DEFAULT_API_TIMEOUT_SECONDS,
    ) -> APISettings:
        values = dict(os.environ if environ is None else environ)
        selected_project = (
            _absolute_path(project_dir)
            if project_dir is not None
            else _default_project_dir(values)
        )
        selected_config = (
            _absolute_path(config_dir)
            if config_dir is not None
            else _default_config_dir(selected_project, values)
        )
        path_values = dict(values)
        path_values["GOST_THREAD_CONFIG_DIR"] = str(selected_config)
        if scope is not None:
            path_values["GOST_THREAD_SCOPE"] = AppScope.parse(scope).value
        path_layout = PathLayout.from_environment(environ=path_values)

        selected_systemd = systemd_dir
        if selected_systemd is None:
            selected_systemd = values.get("GOST_THREAD_SYSTEMD_DIR")
        selected_miners = miners_dir
        if selected_miners is None:
            selected_miners = values.get("GOST_THREAD_MINERS_DIR")
            if selected_miners is None:
                selected_miners = values.get("PEARL_MINERS_DIR")
        selected_scope = scope
        if selected_scope is None:
            selected_scope = values.get("GOST_THREAD_SCOPE")
        selected_systemctl = systemctl_command
        if selected_systemctl is None:
            selected_systemctl = values.get("GOST_THREAD_SYSTEMCTL")
        selected_use_sudo = use_sudo
        if selected_use_sudo is None and "GOST_THREAD_USE_SUDO" in values:
            selected_use_sudo = values["GOST_THREAD_USE_SUDO"] == "1"
        token = values.get("GOST_THREAD_API_TOKEN", "").strip() or None
        selected_cors_origins = cors_origins
        if selected_cors_origins is None:
            selected_cors_origins = values.get(
                "GOST_THREAD_CORS_ORIGINS",
                ",".join(DEFAULT_CORS_ORIGINS),
            )
        selected_role = role or values.get(
            "GOST_THREAD_ROLE",
            APIRole.STANDALONE,
        )
        selected_max_age = float(
            values.get(
                "GOST_THREAD_SIGNATURE_MAX_AGE",
                DEFAULT_SIGNATURE_MAX_AGE_SECONDS,
            )
        )

        return cls(
            config_dir=selected_config,
            project_dir=selected_project,
            systemd_dir=(
                _absolute_path(selected_systemd)
                if selected_systemd is not None
                else None
            ),
            miners_dir=(
                _absolute_path(selected_miners)
                if selected_miners is not None
                else None
            ),
            scope=AppScope.parse(selected_scope) if selected_scope else None,
            systemctl_command=selected_systemctl,
            use_sudo=selected_use_sudo,
            api_token=token,
            cors_origins=_normalize_cors_origins(selected_cors_origins),
            role=APIRole(str(selected_role).strip().lower()),
            oidc_issuer=values.get("GOST_THREAD_OIDC_ISSUER"),
            oidc_audience=values.get("GOST_THREAD_OIDC_AUDIENCE"),
            oidc_jwks_url=values.get("GOST_THREAD_OIDC_JWKS_URL"),
            oidc_algorithms=_normalize_list(
                values.get(
                    "GOST_THREAD_OIDC_ALGORITHMS",
                    ",".join(DEFAULT_OIDC_ALGORITHMS),
                )
            ),
            oidc_roles_claim=values.get(
                "GOST_THREAD_OIDC_ROLES_CLAIM",
                "groups",
            ),
            oidc_required_role=values.get(
                "GOST_THREAD_OIDC_REQUIRED_ROLE"
            ),
            oidc_required_roles=_normalize_list(
                values.get("GOST_THREAD_OIDC_REQUIRED_ROLES", "")
            ),
            oidc_authorized_party=values.get(
                "GOST_THREAD_OIDC_AUTHORIZED_PARTY"
            ),
            gateway_url=values.get("GOST_THREAD_GATEWAY_URL"),
            gateway_enrollment_code=values.get(
                "GOST_THREAD_GATEWAY_ENROLLMENT_CODE"
            ),
            gateway_advertised_endpoint=values.get(
                "GOST_THREAD_GATEWAY_ADVERTISED_ENDPOINT"
            ),
            gateway_status_poll_seconds=float(
                values.get("GOST_THREAD_GATEWAY_STATUS_POLL_SECONDS", "10")
            ),
            gateway_db=path_layout.gateway_db,
            gateway_signing_key=values.get(
                "GOST_THREAD_GATEWAY_SIGNING_KEY"
            ),
            gateway_allowed_node_hosts=_normalize_list(
                values.get(
                    "GOST_THREAD_GATEWAY_ALLOWED_NODE_HOSTS",
                    "",
                )
            ),
            gateway_allowed_sources=_normalize_source_networks(
                values.get(
                    "GOST_THREAD_GATEWAY_ALLOWED_SOURCES",
                    "",
                )
            ),
            gateway_allow_node_http=(
                values.get("GOST_THREAD_GATEWAY_ALLOW_NODE_HTTP") == "1"
            ),
            node_id=values.get("GOST_THREAD_NODE_ID"),
            node_signing_key=values.get("GOST_THREAD_NODE_SIGNING_KEY"),
            signature_max_age=selected_max_age,
            timeout=timeout,
        )

    @classmethod
    def from_config(
        cls,
        config: APIConfig,
        *,
        node_auth: NodeAuthConfig | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
        miners_dir: str | os.PathLike[str] | None = None,
        scope: AppScope | str | None = None,
        systemctl_command: str | None = None,
        use_sudo: bool | None = None,
        timeout: float | None = None,
    ) -> APISettings:
        """Build runtime settings from the typed TOML ``[api]`` section."""

        selected_project = (
            _absolute_path(project_dir)
            if project_dir is not None
            else _default_project_dir({})
        )
        selected_config = (
            _absolute_path(config_dir)
            if config_dir is not None
            else _default_config_dir(selected_project, {})
        )
        selected_scope = AppScope.parse(scope or config.scope)
        role = APIRole(config.role)
        if (
            role is APIRole.NODE
            and node_auth is not None
            and config.gateway.url.strip()
            and config.gateway.url.strip().rstrip("/")
            != node_auth.gateway_url.strip().rstrip("/")
        ):
            raise ValueError(
                "node-auth gateway_url does not match api.gateway.url"
            )
        path_layout = PathLayout(
            scope=selected_scope,
            config_dir=selected_config,
        )
        return cls(
            config_dir=selected_config,
            project_dir=selected_project,
            systemd_dir=(
                _absolute_path(systemd_dir)
                if systemd_dir is not None
                else None
            ),
            miners_dir=(
                _absolute_path(miners_dir)
                if miners_dir is not None
                else None
            ),
            scope=selected_scope,
            systemctl_command=(
                config.systemctl
                if systemctl_command is None
                else systemctl_command
            )
            or None,
            use_sudo=config.use_sudo if use_sudo is None else use_sudo,
            api_token=config.api_token,
            cors_origins=config.cors_origins,
            role=role,
            oidc_issuer=config.oidc.issuer,
            oidc_audience=config.oidc.audience,
            oidc_jwks_url=config.oidc.jwks_url,
            oidc_algorithms=config.oidc.algorithms,
            oidc_roles_claim=config.oidc.roles_claim,
            oidc_required_roles=config.oidc.required_roles,
            oidc_authorized_party=config.oidc.authorized_party,
            gateway_url=(
                node_auth.gateway_url
                if role is APIRole.NODE and node_auth is not None
                else config.gateway.url
            ),
            gateway_enrollment_code=config.gateway.enrollment_code,
            gateway_advertised_endpoint=config.gateway.advertised_endpoint,
            gateway_status_poll_seconds=config.gateway.status_poll_seconds,
            gateway_db=path_layout.gateway_db,
            gateway_signing_key=config.gateway.signing_key or None,
            gateway_allowed_node_hosts=config.gateway.allowed_node_hosts,
            gateway_allowed_sources=config.gateway.allowed_gateway_sources,
            gateway_allow_node_http=config.gateway.allow_node_http,
            node_id=(
                node_auth.node_id
                if role is APIRole.NODE and node_auth is not None
                else None
            ),
            node_signing_key=(
                node_auth.signing_key
                if role is APIRole.NODE and node_auth is not None
                else None
            ),
            signature_max_age=config.signature_max_age,
            timeout=config.timeout if timeout is None else timeout,
        )

    def miner_layout(self, environ: Mapping[str, str] | None = None) -> PathLayout:
        """Return the miner layout using explicit API settings first."""

        base = PathLayout.from_environment(
            scope=self.scope,
            environ=environ,
        )
        if self.config_dir == base.config_dir and self.miners_dir is None:
            return base
        return PathLayout(
            scope=base.scope,
            config_dir=self.config_dir,
            data_dir=base.data_dir,
            cache_dir=base.cache_dir,
            state_dir=base.state_dir,
            log_dir=base.log_dir,
            runtime_dir=base.runtime_dir,
            miners_dir=self.miners_dir or base.miners_dir,
        )

    def runtime_file(
        self,
        environ: Mapping[str, str] | None = None,
    ) -> Path:
        """Return the PathLayout-owned active runtime state file."""

        return self.miner_layout(environ).runtime_state_file
