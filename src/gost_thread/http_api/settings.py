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
from gost_thread.base_utils.endpoint import derive_advertised_endpoint
from gost_thread.config import APIConfig, APIOIDCConfig, NodeAuthConfig

DEFAULT_HOST: Final = "127.0.0.1"
DEFAULT_PORT: Final = 8765
DEFAULT_API_TIMEOUT_SECONDS: Final = 60.0
DEFAULT_CORS_ORIGINS: Final = ("*",)
DEFAULT_OIDC_ALGORITHMS: Final = ("RS256",)
DEFAULT_OIDC_SCOPE: Final = "openid profile email"
DEFAULT_OIDC_TOKEN_ENDPOINT_AUTH_METHOD: Final = "none"
DEFAULT_SESSION_COOKIE_NAME: Final = "__Host-gost_session"
DEFAULT_SESSION_COOKIE_SECURE: Final = True
DEFAULT_SESSION_COOKIE_SAME_SITE: Final = "none"
DEFAULT_SESSION_COOKIE_PATH: Final = "/"
DEFAULT_SESSION_TTL_SECONDS: Final = 28800
DEFAULT_SESSION_IDLE_TTL_SECONDS: Final = 3600
DEFAULT_SESSION_REFRESH_LEEWAY_SECONDS: Final = 60
DEFAULT_SIGNATURE_MAX_AGE_SECONDS: Final = 60.0
OIDC_TOKEN_ENDPOINT_AUTH_METHODS: Final = {
    "none",
    "client_secret_basic",
    "client_secret_post",
}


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


def _configured_file(value: str | os.PathLike[str], root: Path) -> Path:
    path = Path(value).expanduser()
    if not path.is_absolute():
        path = root / path
    return path.resolve(strict=False)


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


def _optional_environment_bool(
    values: Mapping[str, str],
    key: str,
) -> bool | None:
    if key not in values:
        return None
    return values[key].strip().lower() in {"1", "true", "yes", "on"}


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
    host: str = DEFAULT_HOST
    port: int = DEFAULT_PORT
    log_level: str = "info"
    access_log: bool = True
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    api_token: str | None = None
    cors_origins: tuple[str, ...] = DEFAULT_CORS_ORIGINS
    cors_allow_credentials: bool | None = None
    role: APIRole = APIRole.STANDALONE
    oidc_issuer: str | None = None
    oidc_audience: str | None = None
    oidc_jwks_url: str | None = None
    oidc_ca_bundle: Path | None = None
    oidc_algorithms: tuple[str, ...] = DEFAULT_OIDC_ALGORITHMS
    oidc_roles_claim: str = "groups"
    oidc_required_role: str | None = None
    oidc_required_roles: tuple[str, ...] = ()
    oidc_authorized_party: str | None = None
    oidc_scope: str = DEFAULT_OIDC_SCOPE
    oidc_client_id: str | None = None
    oidc_client_secret: str | None = None
    oidc_redirect_uri: str | None = None
    oidc_post_logout_redirect_uri: str | None = None
    oidc_token_endpoint_auth_method: str = (
        DEFAULT_OIDC_TOKEN_ENDPOINT_AUTH_METHOD
    )
    session_cookie_name: str = DEFAULT_SESSION_COOKIE_NAME
    session_cookie_secure: bool = DEFAULT_SESSION_COOKIE_SECURE
    session_cookie_same_site: str = DEFAULT_SESSION_COOKIE_SAME_SITE
    session_cookie_domain: str | None = None
    session_cookie_path: str = DEFAULT_SESSION_COOKIE_PATH
    session_ttl_seconds: int = DEFAULT_SESSION_TTL_SECONDS
    session_idle_ttl_seconds: int = DEFAULT_SESSION_IDLE_TTL_SECONDS
    session_refresh_leeway_seconds: int = (
        DEFAULT_SESSION_REFRESH_LEEWAY_SECONDS
    )
    session_encryption_key: str | None = None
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
        selected_cors_credentials = self.cors_allow_credentials
        if selected_cors_credentials is None:
            selected_cors_credentials = role is APIRole.GATEWAY
        if selected_cors_credentials and "*" in self.cors_origins:
            raise ValueError(
                "CORS credentials require an explicit origin allowlist"
            )
        object.__setattr__(
            self,
            "cors_allow_credentials",
            selected_cors_credentials,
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
        if self.oidc_ca_bundle is not None:
            selected_ca_bundle = _absolute_path(self.oidc_ca_bundle)
            if not selected_ca_bundle.is_file():
                raise ValueError(
                    "oidc_ca_bundle must reference an existing file"
                )
            object.__setattr__(
                self,
                "oidc_ca_bundle",
                selected_ca_bundle,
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
        if self.oidc_client_id is not None:
            object.__setattr__(
                self,
                "oidc_client_id",
                self.oidc_client_id.strip() or None,
            )
        if self.oidc_client_id is None:
            object.__setattr__(
                self,
                "oidc_client_id",
                self.oidc_authorized_party,
            )
        if self.oidc_client_secret is not None:
            object.__setattr__(
                self,
                "oidc_client_secret",
                self.oidc_client_secret.strip() or None,
            )
        for field_name in (
            "oidc_redirect_uri",
            "oidc_post_logout_redirect_uri",
        ):
            value = getattr(self, field_name)
            if value is not None:
                object.__setattr__(
                    self,
                    field_name,
                    value.strip() or None,
                )
        auth_method = self.oidc_token_endpoint_auth_method.strip().lower()
        if auth_method not in OIDC_TOKEN_ENDPOINT_AUTH_METHODS:
            raise ValueError(
                "oidc_token_endpoint_auth_method must be one of: "
                + ", ".join(sorted(OIDC_TOKEN_ENDPOINT_AUTH_METHODS))
            )
        object.__setattr__(
            self,
            "oidc_token_endpoint_auth_method",
            auth_method,
        )
        if auth_method != "none" and self.oidc_client_secret is None:
            raise ValueError(
                "OIDC client_secret is required for the selected "
                "token endpoint auth method"
            )
        selected_oidc_scope = " ".join(self.oidc_scope.split())
        if not selected_oidc_scope:
            raise ValueError("oidc_scope must not be empty")
        object.__setattr__(self, "oidc_scope", selected_oidc_scope)
        selected_cookie_name = self.session_cookie_name.strip()
        if not selected_cookie_name:
            raise ValueError("session_cookie_name must not be empty")
        selected_same_site = self.session_cookie_same_site.strip().lower()
        if selected_same_site not in {"lax", "strict", "none"}:
            raise ValueError(
                "session_cookie_same_site must be lax, strict, or none"
            )
        if selected_same_site == "none" and not self.session_cookie_secure:
            raise ValueError(
                "session_cookie_secure must be true when "
                "session_cookie_same_site is none"
            )
        selected_cookie_path = self.session_cookie_path.strip() or "/"
        selected_cookie_domain = (
            self.session_cookie_domain.strip()
            if self.session_cookie_domain is not None
            else ""
        ) or None
        if selected_cookie_name.startswith("__Host-"):
            if not self.session_cookie_secure:
                raise ValueError("__Host- cookies must be Secure")
            if selected_cookie_path != "/":
                raise ValueError("__Host- cookie path must be '/'")
            if selected_cookie_domain is not None:
                raise ValueError("__Host- cookies must not set a Domain")
        if self.session_ttl_seconds <= 0:
            raise ValueError("session_ttl_seconds must be greater than zero")
        if self.session_idle_ttl_seconds <= 0:
            raise ValueError(
                "session_idle_ttl_seconds must be greater than zero"
            )
        if self.session_idle_ttl_seconds > self.session_ttl_seconds:
            raise ValueError(
                "session_idle_ttl_seconds cannot exceed session_ttl_seconds"
            )
        if self.session_refresh_leeway_seconds <= 0:
            raise ValueError(
                "session_refresh_leeway_seconds must be greater than zero"
            )
        object.__setattr__(self, "session_cookie_name", selected_cookie_name)
        object.__setattr__(self, "session_cookie_same_site", selected_same_site)
        object.__setattr__(self, "session_cookie_path", selected_cookie_path)
        object.__setattr__(
            self,
            "session_cookie_domain",
            selected_cookie_domain,
        )
        if self.session_encryption_key is not None:
            selected_session_key = self.session_encryption_key.strip() or None
            if (
                selected_session_key is not None
                and len(selected_session_key.encode("utf-8")) < 32
            ):
                raise ValueError(
                    "session_encryption_key must contain at least 32 bytes"
                )
            object.__setattr__(
                self,
                "session_encryption_key",
                selected_session_key,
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
        layout: PathLayout | None = None,
    ) -> APISettings:
        values = dict(os.environ if environ is None else environ)
        path_layout = layout or PathLayout.current(
            scope=scope,
            environ=values,
        )
        selected_project = Path(project_dir or path_layout.project_dir)
        selected_config = Path(config_dir or path_layout.config_dir)
        selected_systemd = Path(systemd_dir or path_layout.systemd_dir)
        selected_miners = Path(miners_dir or path_layout.miners_dir)
        selected_scope = path_layout.scope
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
            systemd_dir=selected_systemd,
            miners_dir=selected_miners,
            scope=selected_scope,
            systemctl_command=selected_systemctl,
            use_sudo=selected_use_sudo,
            api_token=token,
            cors_origins=_normalize_cors_origins(selected_cors_origins),
            cors_allow_credentials=_optional_environment_bool(
                values,
                "GOST_THREAD_CORS_ALLOW_CREDENTIALS",
            ),
            role=APIRole(str(selected_role).strip().lower()),
            oidc_issuer=values.get("GOST_THREAD_OIDC_ISSUER"),
            oidc_audience=values.get("GOST_THREAD_OIDC_AUDIENCE"),
            oidc_jwks_url=values.get("GOST_THREAD_OIDC_JWKS_URL"),
            oidc_ca_bundle=(
                _configured_file(
                    ca_bundle,
                    selected_config,
                )
                if (
                    ca_bundle := values.get(
                        "GOST_THREAD_OIDC_CA_BUNDLE",
                        "",
                    ).strip()
                )
                else None
            ),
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
            oidc_scope=values.get(
                "GOST_THREAD_OIDC_SCOPE",
                DEFAULT_OIDC_SCOPE,
            ),
            oidc_client_id=values.get("GOST_THREAD_OIDC_CLIENT_ID"),
            oidc_client_secret=values.get(
                "GOST_THREAD_OIDC_CLIENT_SECRET"
            ),
            oidc_redirect_uri=values.get(
                "GOST_THREAD_OIDC_REDIRECT_URI"
            ),
            oidc_post_logout_redirect_uri=values.get(
                "GOST_THREAD_OIDC_POST_LOGOUT_REDIRECT_URI"
            ),
            oidc_token_endpoint_auth_method=values.get(
                "GOST_THREAD_OIDC_TOKEN_ENDPOINT_AUTH_METHOD",
                DEFAULT_OIDC_TOKEN_ENDPOINT_AUTH_METHOD,
            ),
            session_cookie_name=values.get(
                "GOST_THREAD_SESSION_COOKIE_NAME",
                DEFAULT_SESSION_COOKIE_NAME,
            ),
            session_cookie_secure=(
                values.get("GOST_THREAD_SESSION_COOKIE_SECURE", "1")
                .strip()
                .lower()
                in {"1", "true", "yes", "on"}
            ),
            session_cookie_same_site=values.get(
                "GOST_THREAD_SESSION_COOKIE_SAME_SITE",
                DEFAULT_SESSION_COOKIE_SAME_SITE,
            ),
            session_cookie_domain=values.get(
                "GOST_THREAD_SESSION_COOKIE_DOMAIN"
            ),
            session_cookie_path=values.get(
                "GOST_THREAD_SESSION_COOKIE_PATH",
                DEFAULT_SESSION_COOKIE_PATH,
            ),
            session_ttl_seconds=int(
                values.get(
                    "GOST_THREAD_SESSION_TTL_SECONDS",
                    str(DEFAULT_SESSION_TTL_SECONDS),
                )
            ),
            session_idle_ttl_seconds=int(
                values.get(
                    "GOST_THREAD_SESSION_IDLE_TTL_SECONDS",
                    str(DEFAULT_SESSION_IDLE_TTL_SECONDS),
                )
            ),
            session_refresh_leeway_seconds=int(
                values.get(
                    "GOST_THREAD_SESSION_REFRESH_LEEWAY_SECONDS",
                    str(DEFAULT_SESSION_REFRESH_LEEWAY_SECONDS),
                )
            ),
            session_encryption_key=values.get(
                "GOST_THREAD_SESSION_ENCRYPTION_KEY"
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
        role: APIRole | str | None = None,
        config_dir: str | os.PathLike[str] | None = None,
        project_dir: str | os.PathLike[str] | None = None,
        systemd_dir: str | os.PathLike[str] | None = None,
        miners_dir: str | os.PathLike[str] | None = None,
        scope: AppScope | str | None = None,
        systemctl_command: str | None = None,
        use_sudo: bool | None = None,
        timeout: float | None = None,
        layout: PathLayout | None = None,
    ) -> APISettings:
        """Build runtime settings from the typed TOML ``[api]`` section."""

        selected_layout = layout or PathLayout.current(scope=scope)
        selected_project = Path(project_dir or selected_layout.project_dir)
        selected_config = Path(config_dir or selected_layout.config_dir)
        selected_scope = selected_layout.scope
        if role is not None:
            selected_role = APIRole(str(role).strip().lower())
        else:
            selected_role = APIRole(config.role)
            if selected_role is APIRole.STANDALONE:
                enabled_roles = [
                    candidate
                    for candidate, enabled in (
                        (APIRole.NODE, config.node.enabled),
                        (APIRole.GATEWAY, config.gateway.enabled),
                    )
                    if enabled
                ]
                if len(enabled_roles) == 1:
                    selected_role = enabled_roles[0]
                elif len(enabled_roles) > 1:
                    raise ValueError(
                        "multiple API roles are enabled; select node or gateway"
                    )
        node_config = config.node
        gateway_config = config.gateway
        enrollment_code = (
            config.enrollment.code.strip()
            or gateway_config.enrollment_code.strip()
        )
        oidc_config = (
            config.oidc
            if selected_role is APIRole.GATEWAY
            else APIOIDCConfig()
        )
        if selected_role is APIRole.NODE:
            host = node_config.host
            port = node_config.port
            gateway_url = (
                node_config.gateway_url.strip()
                or gateway_config.url.strip()
            )
            advertised_endpoint = derive_advertised_endpoint(
                listen_host=node_config.host,
                port=node_config.port,
                tls_enabled=bool(
                    node_config.ssl_certfile
                    and node_config.ssl_keyfile
                ),
                advertised_host=node_config.advertised_host,
                advertised_endpoint=node_config.advertised_endpoint,
            )
            allowed_sources = node_config.allowed_gateway_sources
        elif selected_role is APIRole.GATEWAY:
            host = gateway_config.host
            port = gateway_config.port
            gateway_url = (
                gateway_config.public_url.strip()
                or gateway_config.url.strip()
            )
            advertised_endpoint = ""
            allowed_sources = ()
        else:
            host = config.host
            port = config.port
            gateway_url = gateway_config.url.strip()
            advertised_endpoint = gateway_config.advertised_endpoint.strip()
            allowed_sources = gateway_config.allowed_gateway_sources
        if (
            selected_role is APIRole.NODE
            and node_auth is not None
            and gateway_url
            and gateway_url.rstrip("/")
            != node_auth.gateway_url.strip().rstrip("/")
        ):
            raise ValueError(
                "node-auth gateway_url does not match "
                "api.node.gateway_url"
            )
        path_layout = selected_layout
        return cls(
            config_dir=selected_config,
            project_dir=selected_project,
            systemd_dir=Path(systemd_dir or selected_layout.systemd_dir),
            miners_dir=Path(miners_dir or selected_layout.miners_dir),
            scope=selected_scope,
            systemctl_command=(
                config.systemctl
                if systemctl_command is None
                else systemctl_command
            )
            or None,
            use_sudo=config.use_sudo if use_sudo is None else use_sudo,
            host=host,
            port=port,
            log_level=config.log_level,
            access_log=config.access_log,
            ssl_certfile=(
                node_config.ssl_certfile
                if selected_role is APIRole.NODE
                else gateway_config.ssl_certfile
                if selected_role is APIRole.GATEWAY
                else config.ssl_certfile
            ),
            ssl_keyfile=(
                node_config.ssl_keyfile
                if selected_role is APIRole.NODE
                else gateway_config.ssl_keyfile
                if selected_role is APIRole.GATEWAY
                else config.ssl_keyfile
            ),
            api_token=config.api_token,
            cors_origins=config.cors_origins,
            cors_allow_credentials=config.cors_allow_credentials,
            role=selected_role,
            oidc_issuer=oidc_config.issuer,
            oidc_audience=oidc_config.audience,
            oidc_jwks_url=oidc_config.jwks_url,
            oidc_ca_bundle=(
                _configured_file(
                    oidc_config.ca_bundle.strip(),
                    selected_config,
                )
                if oidc_config.ca_bundle.strip()
                else None
            ),
            oidc_algorithms=oidc_config.algorithms,
            oidc_roles_claim=oidc_config.roles_claim,
            oidc_required_roles=oidc_config.required_roles,
            oidc_authorized_party=oidc_config.authorized_party,
            oidc_scope=oidc_config.scope,
            oidc_client_id=oidc_config.client_id or None,
            oidc_client_secret=oidc_config.client_secret or None,
            oidc_redirect_uri=oidc_config.redirect_uri or None,
            oidc_post_logout_redirect_uri=(
                oidc_config.post_logout_redirect_uri or None
            ),
            oidc_token_endpoint_auth_method=(
                oidc_config.token_endpoint_auth_method
            ),
            session_cookie_name=config.gateway.session.cookie_name,
            session_cookie_secure=config.gateway.session.cookie_secure,
            session_cookie_same_site=(
                config.gateway.session.cookie_same_site
            ),
            session_cookie_domain=(
                config.gateway.session.cookie_domain or None
            ),
            session_cookie_path=config.gateway.session.cookie_path,
            session_ttl_seconds=config.gateway.session.ttl_seconds,
            session_idle_ttl_seconds=(
                config.gateway.session.idle_ttl_seconds
            ),
            session_refresh_leeway_seconds=(
                config.gateway.session.refresh_leeway_seconds
            ),
            session_encryption_key=(
                config.gateway.session.encryption_key or None
            ),
            gateway_url=(
                node_auth.gateway_url
                if selected_role is APIRole.NODE and node_auth is not None
                else gateway_url
            ),
            gateway_enrollment_code=enrollment_code,
            gateway_advertised_endpoint=advertised_endpoint,
            gateway_status_poll_seconds=(
                gateway_config.status_poll_seconds
            ),
            gateway_db=path_layout.gateway_db,
            gateway_signing_key=gateway_config.signing_key or None,
            gateway_allowed_node_hosts=(
                gateway_config.allowed_node_hosts
            ),
            gateway_allowed_sources=allowed_sources,
            gateway_allow_node_http=gateway_config.allow_node_http,
            node_id=(
                node_auth.node_id
                if selected_role is APIRole.NODE and node_auth is not None
                else None
            ),
            node_signing_key=(
                node_auth.signing_key
                if selected_role is APIRole.NODE and node_auth is not None
                else None
            ),
            signature_max_age=config.signature_max_age,
            timeout=config.timeout if timeout is None else timeout,
        )

    @property
    def oidc_bff_configured(self) -> bool:
        """Return whether the interactive Gateway Cookie session is usable."""

        return (
            self.role is APIRole.GATEWAY
            and self.oidc_issuer is not None
            and self.oidc_audience is not None
            and self.oidc_client_id is not None
            and self.oidc_redirect_uri is not None
            and self.session_encryption_key is not None
            and len(self.session_encryption_key.encode("utf-8")) >= 32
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
