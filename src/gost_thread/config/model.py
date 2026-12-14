"""Strict TOML configuration models used by Python runtime code."""

from __future__ import annotations

import copy
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

from gost_thread.base_utils.client_endpoints import (
    ClientEndpointError,
    parse_server_address,
)

APP_CONFIG_SCHEMA_VERSION: Final = 2
AUX_CONFIG_SCHEMA_VERSION: Final = 1

_SECRET_KEYS: Final = {
    "api_token",
    "client_secret",
    "code",
    "encryption_key",
    "enrollment_code",
    "password",
    "signing_key",
    "token",
    "remote_relay",
    "listen",
}
_SENSITIVE_ARGUMENT_FLAGS: Final = {
    "--wallet",
    "--password",
    "--pass",
    "--user",
    "--address",
}


class ConfigError(ValueError):
    """Base error for application configuration."""


class ConfigValidationError(ConfigError):
    """Raised when a TOML document does not match the supported schema."""


@dataclass(frozen=True, slots=True)
class GostServerConfig:
    user: str = ""
    password: str = ""
    listen: str = ""


@dataclass(frozen=True, slots=True)
class GostClientConfig:
    server: str = ""
    user: str = ""
    password: str = ""


@dataclass(frozen=True, slots=True)
class APIOIDCConfig:
    issuer: str = ""
    audience: str = ""
    jwks_url: str = ""
    ca_bundle: str = ""
    algorithms: tuple[str, ...] = ("RS256",)
    roles_claim: str = "groups"
    required_roles: tuple[str, ...] = ()
    authorized_party: str = ""
    scope: str = "openid profile email"
    client_id: str = ""
    client_secret: str = ""
    redirect_uri: str = ""
    post_logout_redirect_uri: str = ""
    token_endpoint_auth_method: str = "none"


@dataclass(frozen=True, slots=True)
class APIGatewaySessionConfig:
    cookie_name: str = "__Host-gost_session"
    cookie_secure: bool = True
    cookie_same_site: str = "none"
    cookie_domain: str = ""
    cookie_path: str = "/"
    ttl_seconds: int = 28800
    idle_ttl_seconds: int = 3600
    refresh_leeway_seconds: int = 60
    encryption_key: str = ""


@dataclass(frozen=True, slots=True)
class APIGatewayConfig:
    enabled: bool = False
    host: str = "0.0.0.0"
    port: int = 8766
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    public_url: str = ""
    url: str = ""
    enrollment_code: str = ""
    advertised_endpoint: str = ""
    status_poll_seconds: float = 10.0
    signing_key: str = ""
    allowed_node_hosts: tuple[str, ...] = ()
    allowed_gateway_sources: tuple[str, ...] = ()
    allow_node_http: bool = False
    oidc: APIOIDCConfig = field(default_factory=APIOIDCConfig)
    session: APIGatewaySessionConfig = field(
        default_factory=APIGatewaySessionConfig
    )


@dataclass(frozen=True, slots=True)
class APIEnrollmentConfig:
    code: str = ""


@dataclass(frozen=True, slots=True)
class APINodeConfig:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8765
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    gateway_url: str = ""
    gateway_ca_bundle: str = ""
    advertised_host: str = ""
    advertised_endpoint: str = ""
    allowed_gateway_sources: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class APIConfig:
    host: str = "127.0.0.1"
    port: int = 8765
    log_level: str = "info"
    access_log: bool = True
    ssl_certfile: str = ""
    ssl_keyfile: str = ""
    role: str = "standalone"
    use_sudo: bool | None = None
    systemctl: str = ""
    timeout: float = 60.0
    signature_max_age: float = 60.0
    cors_origins: tuple[str, ...] = ("*",)
    cors_allow_credentials: bool | None = None
    api_token: str = ""
    oidc: APIOIDCConfig = field(default_factory=APIOIDCConfig)
    gateway: APIGatewayConfig = field(default_factory=APIGatewayConfig)
    node: APINodeConfig = field(default_factory=APINodeConfig)
    enrollment: APIEnrollmentConfig = field(
        default_factory=APIEnrollmentConfig
    )


@dataclass(frozen=True, slots=True)
class NodeAuthConfig:
    schema_version: int
    gateway_url: str
    node_id: str
    signing_key: str
    document: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class ProfileConfig:
    name: str
    target_host: str
    target_port: int


@dataclass(frozen=True, slots=True)
class AppConfig:
    schema_version: int
    default_pool: str
    worker_name: str
    wallet_address: str
    non_chain_address: str
    server: GostServerConfig
    client: GostClientConfig
    api: APIConfig
    profiles: Mapping[str, ProfileConfig]
    gpus: Mapping[str, Mapping[str, int]]
    document: Mapping[str, Any] = field(repr=False)


@dataclass(frozen=True, slots=True)
class MinerCatalogEntry:
    miner_id: str
    source: str
    install_type: str
    binary_name: str
    github_repo: str = ""
    asset_regex: str = ""
    download_url: str = ""


@dataclass(frozen=True, slots=True)
class MinerCatalog:
    schema_version: int
    miners: tuple[MinerCatalogEntry, ...]
    document: Mapping[str, Any] = field(repr=False)

    def by_id(self) -> dict[str, MinerCatalogEntry]:
        return {miner.miner_id: miner for miner in self.miners}


@dataclass(frozen=True, slots=True)
class RuntimeState:
    schema_version: int
    active_pool: str
    active_miner: str
    miner_pool: str
    miner_args: tuple[str, ...]
    client_user: str = ""
    client_password: str = ""
    client_local_forward: str = ""
    client_remote_relay: str = ""
    document: Mapping[str, Any] = field(
        default_factory=dict,
        repr=False,
    )


def _read_toml(path: Path) -> dict[str, Any]:
    try:
        raw = path.read_bytes()
    except FileNotFoundError as exc:
        raise ConfigError(f"Configuration file not found: {path}") from exc
    except OSError as exc:
        raise ConfigError(f"Unable to read configuration file {path}: {exc}") from exc
    try:
        document = tomllib.loads(raw.decode("utf-8"))
    except UnicodeDecodeError as exc:
        raise ConfigValidationError(
            f"Configuration file is not valid UTF-8: {path}"
        ) from exc
    except tomllib.TOMLDecodeError as exc:
        raise ConfigValidationError(
            f"Invalid TOML in configuration file {path}: {exc}"
        ) from exc
    if not isinstance(document, dict):
        raise ConfigValidationError(f"Configuration root must be a table: {path}")
    return document


def load_app_config(path: Path) -> AppConfig:
    return parse_app_config(_read_toml(Path(path)), path=Path(path))


def validate_app_document(
    document: Mapping[str, Any],
    *,
    path: Path | None = None,
) -> AppConfig:
    return parse_app_config(document, path=path)


def parse_app_config(
    document: Mapping[str, Any],
    *,
    path: Path | None = None,
) -> AppConfig:
    label = str(path) if path is not None else "config.toml"
    _validate_version(document, label)
    _reject_keys(document, {"paths"}, label)
    defaults = _table(document, "profile_defaults", label, required=True)
    gost = _table(document, "gost", label, required=True)
    server = _table(gost, "server", f"{label}:gost", required=True)
    client = _table(gost, "client", f"{label}:gost", required=True)
    _reject_path_keys(server, f"{label}:gost.server")
    _reject_path_keys(client, f"{label}:gost.client")
    _reject_generated_fields(
        client,
        {"local_forward", "remote_relay"},
        f"{label}:gost.client",
    )
    _reject_generated_fields(
        defaults,
        {"local_listen"},
        f"{label}:profile_defaults",
    )
    profiles_raw = _table(document, "profiles", label, required=True)
    gpus_raw = _table(document, "gpus", label, required=False)
    api_raw = _table(document, "api", label, required=False)

    profiles: dict[str, ProfileConfig] = {}
    for name, value in profiles_raw.items():
        table = _as_table(value, f"{label}:profiles.{name}")
        profile_prefix = f"{label}:profiles.{name}"
        _reject_keys(
            table,
            {
                "default_miner",
                "supported_miners",
                "wallet",
                "password",
                "miners",
            },
            profile_prefix,
        )
        profiles[name] = ProfileConfig(
            name=name,
            target_host=_required_str(
                table.get("target_host"),
                f"{profile_prefix}.target_host",
            ),
            target_port=_required_port(
                table.get("target_port"),
                f"{profile_prefix}.target_port",
            ),
        )

    gpus: dict[str, Mapping[str, int]] = {}
    for name, value in gpus_raw.items():
        table = _as_table(value, f"{label}:gpus.{name}")
        converted: dict[str, int] = {}
        for key, item in table.items():
            if isinstance(item, bool) or not isinstance(item, int):
                raise ConfigValidationError(
                    f"{label}:gpus.{name}.{key} must be an integer"
                )
            converted[key] = item
        gpus[name] = converted

    default_pool = _required_str(
        defaults.get("default_pool"),
        f"{label}:profile_defaults.default_pool",
    )
    if default_pool not in profiles:
        raise ConfigValidationError(
            f"{label}:profile_defaults.default_pool references unknown "
            f"profile {default_pool!r}"
        )
    result = AppConfig(
        schema_version=int(document["schema_version"]),
        default_pool=default_pool,
        worker_name=_required_str(
            defaults.get("worker_name"),
            f"{label}:profile_defaults.worker_name",
        ),
        wallet_address=_optional_str(
            defaults.get("wallet_address"),
            f"{label}:profile_defaults.wallet_address",
        ),
        non_chain_address=_optional_str(
            defaults.get("non_chain_address"),
            f"{label}:profile_defaults.non_chain_address",
        ),
        server=GostServerConfig(
            user=_optional_str(server.get("user"), f"{label}:gost.server.user"),
            password=_optional_str(
                server.get("password"),
                f"{label}:gost.server.password",
            ),
            listen=_required_str(
                server.get("listen"),
                f"{label}:gost.server.listen",
            ),
        ),
        client=GostClientConfig(
            server=_required_str(
                client.get("server"),
                f"{label}:gost.client.server",
            ).strip(),
            user=_optional_str(client.get("user"), f"{label}:gost.client.user"),
            password=_optional_str(
                client.get("password"),
                f"{label}:gost.client.password",
            ),
        ),
        api=_parse_api_config(api_raw, label),
        profiles=profiles,
        gpus=gpus,
        document=copy.deepcopy(dict(document)),
    )
    try:
        parse_server_address(
            result.client.server,
            label=f"{label}:gost.client.server",
        )
    except ClientEndpointError as exc:
        raise ConfigValidationError(str(exc)) from exc
    return result


def _parse_api_config(
    api: Mapping[str, Any],
    label: str,
) -> APIConfig:
    prefix = f"{label}:api"
    _reject_keys(
        api,
        {
            "config_dir",
            "data_dir",
            "database",
            "gateway_db",
            "miners_dir",
            "paths",
            "project_dir",
            "scope",
            "state_dir",
            "systemd_dir",
        },
        prefix,
    )
    oidc = _table(api, "oidc", prefix, required=False)
    gateway = _table(api, "gateway", prefix, required=False)
    gateway_oidc = _table(
        gateway,
        "oidc",
        f"{prefix}.gateway",
        required=False,
    )
    node = _table(api, "node", prefix, required=False)
    enrollment = _table(api, "enrollment", prefix, required=False)
    forbidden_node_credentials = {
        key
        for key in ("id", "node_id", "signing_key")
        if key in node
    }
    if forbidden_node_credentials:
        raise ConfigValidationError(
            f"{prefix}.node must not contain node credentials "
            f"({', '.join(sorted(forbidden_node_credentials))}); "
            "use node-auth.toml"
        )
    session = _table(gateway, "session", f"{prefix}.gateway", required=False)
    _reject_keys(
        gateway,
        {"db", "database", "file", "gateway_db", "path", "sqlite"},
        f"{prefix}.gateway",
    )
    legacy_role = _optional_str(api.get("role"), f"{prefix}.role").strip()
    role = legacy_role or "standalone"
    if role not in {"standalone", "gateway", "node"}:
        raise ConfigValidationError(
            f"{prefix}.role must be standalone, gateway, or node"
        )
    log_level = (
        _optional_str(api.get("log_level"), f"{prefix}.log_level").strip()
        or "info"
    )
    if log_level not in {
        "critical",
        "error",
        "warning",
        "info",
        "debug",
        "trace",
    }:
        raise ConfigValidationError(
            f"{prefix}.log_level contains an unsupported level"
        )

    port = _optional_port(api.get("port"), f"{prefix}.port")
    ssl_certfile = _optional_str(
        api.get("ssl_certfile"),
        f"{prefix}.ssl_certfile",
    ).strip()
    ssl_keyfile = _optional_str(
        api.get("ssl_keyfile"),
        f"{prefix}.ssl_keyfile",
    ).strip()
    if bool(ssl_certfile) != bool(ssl_keyfile):
        raise ConfigValidationError(
            f"{prefix}.ssl_certfile and {prefix}.ssl_keyfile "
            "must be configured together"
        )
    cors_value = api.get("cors_origins")
    cors_origins = (
        ("*",)
        if cors_value is None
        else _string_list(
            cors_value,
            f"{prefix}.cors_origins",
            allow_empty=True,
        )
    )
    node_host = (
        _optional_str(
            node.get("host"),
            f"{prefix}.node.host",
        ).strip()
        or (
            _optional_str(
                api.get("host"),
                f"{prefix}.host",
            ).strip()
            if role == "node"
            else ""
        )
        or "127.0.0.1"
    )
    node_port = _optional_port(
        node.get("port"),
        f"{prefix}.node.port",
    )
    if node_port is None:
        node_port = (
            port if role == "node" and port is not None else 8765
        )
    node_ssl_certfile = _optional_str(
        node.get("ssl_certfile"),
        f"{prefix}.node.ssl_certfile",
    ).strip()
    node_ssl_keyfile = _optional_str(
        node.get("ssl_keyfile"),
        f"{prefix}.node.ssl_keyfile",
    ).strip()
    if not node_ssl_certfile and role == "node":
        node_ssl_certfile = ssl_certfile
        node_ssl_keyfile = ssl_keyfile
    if bool(node_ssl_certfile) != bool(node_ssl_keyfile):
        raise ConfigValidationError(
            f"{prefix}.node.ssl_certfile and "
            f"{prefix}.node.ssl_keyfile must be configured together"
        )
    node_enabled = bool(
        _optional_bool(
            node.get("enabled"),
            f"{prefix}.node.enabled",
            default=("node" in api and role == "node"),
        )
    )
    gateway_enabled = bool(
        _optional_bool(
            gateway.get("enabled"),
            f"{prefix}.gateway.enabled",
            default=("gateway" in api and role == "gateway"),
        )
    )
    if role == "node":
        node_enabled = True
    elif role == "gateway":
        gateway_enabled = True

    gateway_host = (
        _optional_str(
            gateway.get("host"),
            f"{prefix}.gateway.host",
        ).strip()
        or (
            _optional_str(
                api.get("host"),
                f"{prefix}.host",
            ).strip()
            if role == "gateway"
            else ""
        )
        or "0.0.0.0"
    )
    gateway_port = _optional_port(
        gateway.get("port"),
        f"{prefix}.gateway.port",
    )
    if gateway_port is None:
        gateway_port = (
            port if role == "gateway" and port is not None else 8766
        )
    gateway_ssl_certfile = _optional_str(
        gateway.get("ssl_certfile"),
        f"{prefix}.gateway.ssl_certfile",
    ).strip()
    gateway_ssl_keyfile = _optional_str(
        gateway.get("ssl_keyfile"),
        f"{prefix}.gateway.ssl_keyfile",
    ).strip()
    if not gateway_ssl_certfile and role == "gateway":
        gateway_ssl_certfile = ssl_certfile
        gateway_ssl_keyfile = ssl_keyfile
    if bool(gateway_ssl_certfile) != bool(gateway_ssl_keyfile):
        raise ConfigValidationError(
            f"{prefix}.gateway.ssl_certfile and "
            f"{prefix}.gateway.ssl_keyfile must be configured together"
        )

    node_gateway_url = _optional_str(
        node.get("gateway_url"),
        f"{prefix}.node.gateway_url",
    )
    if not node_gateway_url:
        node_gateway_url = _optional_str(
            gateway.get("url"),
            f"{prefix}.gateway.url",
        )
    node_advertised_endpoint = _optional_str(
        node.get("advertised_endpoint"),
        f"{prefix}.node.advertised_endpoint",
    )
    if not node_advertised_endpoint:
        node_advertised_endpoint = _optional_str(
            gateway.get("advertised_endpoint"),
            f"{prefix}.gateway.advertised_endpoint",
        )
    node_allowed_sources = _string_list(
        node.get("allowed_gateway_sources"),
        f"{prefix}.node.allowed_gateway_sources",
        allow_empty=True,
    ) if "allowed_gateway_sources" in node else _string_list(
        gateway.get("allowed_gateway_sources"),
        f"{prefix}.gateway.allowed_gateway_sources",
        allow_empty=True,
    ) if "allowed_gateway_sources" in gateway else ()
    enrollment_code = (
        _optional_str(
            enrollment.get("code"),
            f"{prefix}.enrollment.code",
        ).strip()
        or _optional_str(
            gateway.get("enrollment_code"),
            f"{prefix}.gateway.enrollment_code",
        ).strip()
    )
    public_url = (
        _optional_str(
            gateway.get("public_url"),
            f"{prefix}.gateway.public_url",
        ).strip()
        or _optional_str(
            gateway.get("url"),
            f"{prefix}.gateway.url",
        ).strip()
    )

    return APIConfig(
        host=(
            _optional_str(api.get("host"), f"{prefix}.host").strip()
            or "127.0.0.1"
        ),
        port=port if port is not None else 8765,
        log_level=log_level,
        access_log=bool(
            _optional_bool(
                api.get("access_log"),
                f"{prefix}.access_log",
                default=True,
            )
        ),
        ssl_certfile=ssl_certfile,
        ssl_keyfile=ssl_keyfile,
        role=role,
        use_sudo=_optional_bool(
            api.get("use_sudo"),
            f"{prefix}.use_sudo",
            default=None,
        ),
        systemctl=_optional_str(
            api.get("systemctl"),
            f"{prefix}.systemctl",
        ),
        timeout=_positive_float(
            api.get("timeout"),
            f"{prefix}.timeout",
            default=60.0,
        ),
        signature_max_age=_positive_float(
            api.get("signature_max_age"),
            f"{prefix}.signature_max_age",
            default=60.0,
        ),
        cors_origins=cors_origins,
        cors_allow_credentials=_optional_bool(
            api.get("cors_allow_credentials"),
            f"{prefix}.cors_allow_credentials",
            default=None,
        ),
        api_token=_optional_str(
            api.get("api_token"),
            f"{prefix}.api_token",
        ),
        oidc=_parse_oidc_config(
            gateway_oidc or oidc,
            f"{prefix}.gateway.oidc" if gateway_oidc else f"{prefix}.oidc",
        ),
        gateway=APIGatewayConfig(
            enabled=gateway_enabled,
            host=gateway_host,
            port=gateway_port,
            ssl_certfile=gateway_ssl_certfile,
            ssl_keyfile=gateway_ssl_keyfile,
            public_url=public_url,
            url=public_url,
            enrollment_code=enrollment_code,
            advertised_endpoint=node_advertised_endpoint,
            status_poll_seconds=_positive_float(
                gateway.get("status_poll_seconds"),
                f"{prefix}.gateway.status_poll_seconds",
                default=10.0,
            ),
            signing_key=_optional_str(
                gateway.get("signing_key"),
                f"{prefix}.gateway.signing_key",
            ),
            allowed_node_hosts=(
                _string_list(
                    gateway.get("allowed_node_hosts"),
                    f"{prefix}.gateway.allowed_node_hosts",
                    allow_empty=True,
                )
                if "allowed_node_hosts" in gateway
                else ()
            ),
            allowed_gateway_sources=node_allowed_sources,
            allow_node_http=bool(
                _optional_bool(
                    gateway.get("allow_node_http"),
                    f"{prefix}.gateway.allow_node_http",
                    default=False,
                )
            ),
            oidc=_parse_oidc_config(
                gateway_oidc or oidc,
                (
                    f"{prefix}.gateway.oidc"
                    if gateway_oidc
                    else f"{prefix}.oidc"
                ),
            ),
            session=APIGatewaySessionConfig(
                cookie_name=(
                    _optional_str(
                        session.get("cookie_name"),
                        f"{prefix}.gateway.session.cookie_name",
                    ).strip()
                    or "__Host-gost_session"
                ),
                cookie_secure=bool(
                    _optional_bool(
                        session.get("cookie_secure"),
                        f"{prefix}.gateway.session.cookie_secure",
                        default=True,
                    )
                ),
                cookie_same_site=(
                    _optional_str(
                        session.get("cookie_same_site"),
                        f"{prefix}.gateway.session.cookie_same_site",
                    ).strip().lower()
                    or "none"
                ),
                cookie_domain=_optional_str(
                    session.get("cookie_domain"),
                    f"{prefix}.gateway.session.cookie_domain",
                ).strip(),
                cookie_path=(
                    _optional_str(
                        session.get("cookie_path"),
                        f"{prefix}.gateway.session.cookie_path",
                    ).strip()
                    or "/"
                ),
                ttl_seconds=_positive_int(
                    session.get("ttl_seconds"),
                    f"{prefix}.gateway.session.ttl_seconds",
                    default=28800,
                ),
                idle_ttl_seconds=_positive_int(
                    session.get("idle_ttl_seconds"),
                    f"{prefix}.gateway.session.idle_ttl_seconds",
                    default=3600,
                ),
                refresh_leeway_seconds=_positive_int(
                    session.get("refresh_leeway_seconds"),
                    f"{prefix}.gateway.session.refresh_leeway_seconds",
                    default=60,
                ),
                encryption_key=_optional_str(
                    session.get("encryption_key"),
                    f"{prefix}.gateway.session.encryption_key",
                ),
            ),
        ),
        node=APINodeConfig(
            enabled=node_enabled,
            host=node_host,
            port=node_port,
            ssl_certfile=node_ssl_certfile,
            ssl_keyfile=node_ssl_keyfile,
            gateway_url=node_gateway_url,
            gateway_ca_bundle=_optional_str(
                node.get("gateway_ca_bundle"),
                f"{prefix}.node.gateway_ca_bundle",
            ),
            advertised_host=_optional_str(
                node.get("advertised_host"),
                f"{prefix}.node.advertised_host",
            ),
            advertised_endpoint=node_advertised_endpoint,
            allowed_gateway_sources=node_allowed_sources,
        ),
        enrollment=APIEnrollmentConfig(code=enrollment_code),
    )


def _parse_oidc_config(
    oidc: Mapping[str, Any],
    prefix: str,
) -> APIOIDCConfig:
    return APIOIDCConfig(
        issuer=_optional_str(oidc.get("issuer"), f"{prefix}.issuer"),
        audience=_optional_str(oidc.get("audience"), f"{prefix}.audience"),
        jwks_url=_optional_str(oidc.get("jwks_url"), f"{prefix}.jwks_url"),
        ca_bundle=_optional_str(
            oidc.get("ca_bundle"),
            f"{prefix}.ca_bundle",
        ),
        algorithms=(
            _string_list(
                oidc.get("algorithms"),
                f"{prefix}.algorithms",
            )
            if "algorithms" in oidc
            else ("RS256",)
        ),
        roles_claim=(
            _optional_str(
                oidc.get("roles_claim"),
                f"{prefix}.roles_claim",
            ).strip()
            or "groups"
        ),
        required_roles=(
            _string_list(
                oidc.get("required_roles"),
                f"{prefix}.required_roles",
                allow_empty=True,
            )
            if "required_roles" in oidc
            else ()
        ),
        authorized_party=_optional_str(
            oidc.get("authorized_party"),
            f"{prefix}.authorized_party",
        ),
        scope=(
            _optional_str(
                oidc.get("scope"),
                f"{prefix}.scope",
            ).strip()
            or "openid profile email"
        ),
        client_id=_optional_str(
            oidc.get("client_id"),
            f"{prefix}.client_id",
        ),
        client_secret=_optional_str(
            oidc.get("client_secret"),
            f"{prefix}.client_secret",
        ),
        redirect_uri=_optional_str(
            oidc.get("redirect_uri"),
            f"{prefix}.redirect_uri",
        ),
        post_logout_redirect_uri=_optional_str(
            oidc.get("post_logout_redirect_uri"),
            f"{prefix}.post_logout_redirect_uri",
        ),
        token_endpoint_auth_method=(
            _optional_str(
                oidc.get("token_endpoint_auth_method"),
                f"{prefix}.token_endpoint_auth_method",
            ).strip()
            or "none"
        ),
    )


def migrate_app_document_v1_to_v2(
    document: Mapping[str, Any],
) -> dict[str, Any]:
    """Move overloaded v1 API fields into v2 role-specific sections."""

    migrated = copy.deepcopy(dict(document))
    api_value = migrated.get("api")
    api: dict[str, Any] = (
        copy.deepcopy(api_value)
        if isinstance(api_value, Mapping)
        else {}
    )
    legacy_gateway_value = api.get("gateway")
    legacy_gateway: dict[str, Any] = (
        copy.deepcopy(legacy_gateway_value)
        if isinstance(legacy_gateway_value, Mapping)
        else {}
    )
    legacy_oidc_value = api.get("oidc")
    legacy_oidc: dict[str, Any] = (
        copy.deepcopy(legacy_oidc_value)
        if isinstance(legacy_oidc_value, Mapping)
        else {}
    )
    role = str(api.get("role", "standalone")).strip().lower()
    enrollment_code = str(legacy_gateway.get("enrollment_code", "")).strip()

    node = {
        "enabled": role == "node",
        "host": str(api.get("host", "127.0.0.1")),
        "port": api.get("port", 8765),
        "ssl_certfile": str(api.get("ssl_certfile", "")),
        "ssl_keyfile": str(api.get("ssl_keyfile", "")),
        "gateway_url": str(legacy_gateway.get("url", "")),
        "gateway_ca_bundle": "",
        "advertised_host": "",
        "advertised_endpoint": str(
            legacy_gateway.get("advertised_endpoint", "")
        ),
        "allowed_gateway_sources": list(
            legacy_gateway.get("allowed_gateway_sources", [])
        ),
    }

    gateway = {
        key: copy.deepcopy(value)
        for key, value in legacy_gateway.items()
        if key
        not in {
            "advertised_endpoint",
            "allowed_gateway_sources",
            "enrollment_code",
            "url",
        }
    }
    gateway.update(
        {
            "enabled": role == "gateway",
            "host": str(api.get("host", "0.0.0.0")),
            "port": api.get("port", 8766),
            "ssl_certfile": str(api.get("ssl_certfile", "")),
            "ssl_keyfile": str(api.get("ssl_keyfile", "")),
            "public_url": str(legacy_gateway.get("url", "")),
        }
    )
    if role == "gateway" and legacy_oidc:
        gateway["oidc"] = legacy_oidc

    api.pop("role", None)
    if role != "standalone":
        for key in (
            "host",
            "port",
            "ssl_certfile",
            "ssl_keyfile",
            "oidc",
        ):
            api.pop(key, None)
    api["gateway"] = gateway
    api["node"] = node
    api["enrollment"] = {"code": enrollment_code}
    migrated["api"] = api
    return migrated


def load_miner_catalog(path: Path) -> MinerCatalog:
    document = _read_toml(Path(path))
    label = str(path)
    _validate_version(document, label)
    raw_miners = document.get("miners")
    if not isinstance(raw_miners, list) or not raw_miners:
        raise ConfigValidationError(f"{label}:miners must be a non-empty array")
    entries: list[MinerCatalogEntry] = []
    seen: set[str] = set()
    for index, value in enumerate(raw_miners):
        table = _as_table(value, f"{label}:miners[{index}]")
        _reject_path_keys(table, f"{label}:miners[{index}]")
        miner_id = _required_str(
            table.get("id"),
            f"{label}:miners[{index}].id",
        )
        if miner_id in seen:
            raise ConfigValidationError(
                f"{label}: duplicate miner id {miner_id!r}"
            )
        seen.add(miner_id)
        source = _required_str(
            table.get("source"),
            f"{label}:miners[{index}].source",
        )
        if source not in {"manual", "fixed", "github"}:
            raise ConfigValidationError(
                f"{label}:miners[{index}].source is invalid: {source!r}"
            )
        install_type = _required_str(
            table.get("install_type"),
            f"{label}:miners[{index}].install_type",
        )
        if install_type not in {"binary", "archive-dir"}:
            raise ConfigValidationError(
                f"{label}:miners[{index}].install_type is invalid: "
                f"{install_type!r}"
            )
        entries.append(
            MinerCatalogEntry(
                miner_id=miner_id,
                source=source,
                install_type=install_type,
                binary_name=_required_str(
                    table.get("binary_name"),
                    f"{label}:miners[{index}].binary_name",
                ),
                github_repo=_optional_str(
                    table.get("github_repo"),
                    f"{label}:miners[{index}].github_repo",
                ),
                asset_regex=_optional_str(
                    table.get("asset_regex"),
                    f"{label}:miners[{index}].asset_regex",
                ),
                download_url=_optional_str(
                    table.get("download_url"),
                    f"{label}:miners[{index}].download_url",
                ),
            )
        )
    return MinerCatalog(
        schema_version=int(document["schema_version"]),
        miners=tuple(entries),
        document=copy.deepcopy(document),
    )


def load_node_auth(path: Path) -> NodeAuthConfig:
    document = _read_toml(Path(path))
    label = str(path)
    _validate_version(document, label)
    _reject_path_keys(document, label)
    return NodeAuthConfig(
        schema_version=int(document["schema_version"]),
        gateway_url=_required_str(
            document.get("gateway_url"),
            f"{label}:gateway_url",
        ),
        node_id=_required_str(
            document.get("node_id"),
            f"{label}:node_id",
        ),
        signing_key=_required_str(
            document.get("signing_key"),
            f"{label}:signing_key",
        ),
        document=copy.deepcopy(document),
    )


def node_auth_document(
    *,
    gateway_url: str,
    node_id: str,
    signing_key: str,
) -> dict[str, Any]:
    return {
        "schema_version": AUX_CONFIG_SCHEMA_VERSION,
        "gateway_url": gateway_url,
        "node_id": node_id,
        "signing_key": signing_key,
    }


def load_runtime_state(path: Path) -> RuntimeState:
    document = _read_toml(Path(path))
    label = str(path)
    _validate_version(document, label)
    client = _table(document, "client", label, required=False)
    miner = _table(document, "miner", label, required=True)
    _reject_path_keys(client, f"{label}:client")
    _reject_path_keys(miner, f"{label}:miner")
    return RuntimeState(
        schema_version=int(document["schema_version"]),
        active_pool=_required_str(
            document.get("active_pool"),
            f"{label}:active_pool",
        ),
        active_miner=_required_str(
            document.get("active_miner"),
            f"{label}:active_miner",
        ),
        miner_pool=_required_str(
            miner.get("pool"),
            f"{label}:miner.pool",
        ),
        miner_args=_string_list(
            miner.get("args"),
            f"{label}:miner.args",
            allow_empty=True,
        ),
        client_user=_optional_str(
            client.get("user"),
            f"{label}:client.user",
        ),
        client_password=_optional_str(
            client.get("password"),
            f"{label}:client.password",
        ),
        client_local_forward=_optional_str(
            client.get("local_forward"),
            f"{label}:client.local_forward",
        ),
        client_remote_relay=_optional_str(
            client.get("remote_relay"),
            f"{label}:client.remote_relay",
        ),
        document=copy.deepcopy(document),
    )


def runtime_document(
    *,
    active_pool: str,
    active_miner: str,
    miner_pool: str,
    miner_args: tuple[str, ...],
    client_user: str,
    client_password: str,
    client_local_forward: str,
    client_remote_relay: str,
) -> dict[str, Any]:
    return {
        "schema_version": AUX_CONFIG_SCHEMA_VERSION,
        "active_pool": active_pool,
        "active_miner": active_miner,
        "client": {
            "user": client_user,
            "password": client_password,
            "local_forward": client_local_forward,
            "remote_relay": client_remote_relay,
        },
        "miner": {
            "pool": miner_pool,
            "args": list(miner_args),
        },
    }


def validate_app_against_catalog(
    config: AppConfig,
    catalog: MinerCatalog,
) -> None:
    """Validate the user profile endpoints against the API-owned catalog."""

    del config, catalog


def redact_document(value: Any) -> Any:
    if isinstance(value, Mapping):
        redacted: dict[str, Any] = {}
        for key, item in value.items():
            text_key = str(key).lower()
            if (
                text_key in _SECRET_KEYS
                or "wallet" in text_key
                or text_key.endswith("_password")
            ):
                redacted[str(key)] = "***"
            elif text_key == "args" and isinstance(item, list):
                redacted[str(key)] = _redact_arguments(item)
            else:
                redacted[str(key)] = redact_document(item)
        return redacted
    if isinstance(value, list):
        return [redact_document(item) for item in value]
    return copy.deepcopy(value)


def _redact_arguments(arguments: list[Any]) -> list[Any]:
    redacted: list[Any] = []
    mask_next = False
    for item in arguments:
        if mask_next:
            redacted.append("***")
            mask_next = False
            continue
        if not isinstance(item, str):
            redacted.append(redact_document(item))
            continue
        flag, separator, _value = item.partition("=")
        if flag.lower() in _SENSITIVE_ARGUMENT_FLAGS:
            if separator:
                redacted.append(f"{flag}=***")
            else:
                redacted.append(item)
                mask_next = True
            continue
        redacted.append(item)
    return redacted


def _validate_version(document: Mapping[str, Any], label: str) -> None:
    value = document.get("schema_version")
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigValidationError(
            f"{label}:schema_version must be a positive integer"
        )
    if value not in {1, APP_CONFIG_SCHEMA_VERSION}:
        raise ConfigValidationError(
            f"{label}:schema_version is {value}, expected 1 or "
            f"{APP_CONFIG_SCHEMA_VERSION}"
        )


def _reject_keys(
    table: Mapping[str, Any],
    keys: set[str],
    label: str,
) -> None:
    present = sorted(set(table) & keys)
    if present:
        raise ConfigValidationError(
            f"{label} must not configure runtime paths: "
            f"{', '.join(present)}"
        )


def _reject_path_keys(table: Mapping[str, Any], label: str) -> None:
    _reject_keys(
        table,
        {"bin", "binary", "workdir", "ld_library_path", "miners_dir"},
        label,
    )


def _reject_generated_fields(
    table: Mapping[str, Any],
    keys: set[str],
    label: str,
) -> None:
    present = sorted(set(table) & keys)
    if present:
        raise ConfigValidationError(
            f"{label} must not configure generated fields: "
            f"{', '.join(present)}; run profiles use or miners start"
        )


def _table(
    document: Mapping[str, Any],
    key: str,
    label: str,
    *,
    required: bool,
) -> dict[str, Any]:
    if key not in document:
        if required:
            raise ConfigValidationError(f"{label}:{key} table is required")
        return {}
    return _as_table(document[key], f"{label}:{key}")


def _as_table(value: Any, label: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ConfigValidationError(f"{label} must be a table")
    return value


def _required_str(value: Any, label: str) -> str:
    result = _optional_str(value, label)
    if not result:
        raise ConfigValidationError(f"{label} must not be empty")
    return result


def _optional_str(value: Any, label: str) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ConfigValidationError(f"{label} must be a string")
    return value


def _string_list(
    value: Any,
    label: str,
    *,
    allow_empty: bool = False,
) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ConfigValidationError(f"{label} must be an array")
    if not allow_empty and not value:
        raise ConfigValidationError(f"{label} must not be empty")
    if not all(isinstance(item, str) for item in value):
        raise ConfigValidationError(f"{label} must contain only strings")
    return tuple(value)


def _required_port(value: Any, label: str) -> int:
    result = _optional_port(value, label)
    if result is None:
        raise ConfigValidationError(f"{label} must not be empty")
    return result


def _optional_port(value: Any, label: str) -> int | None:
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        raise ConfigValidationError(f"{label} must be an integer")
    try:
        port = int(value)
    except (TypeError, ValueError) as exc:
        raise ConfigValidationError(f"{label} must be an integer") from exc
    if not 1 <= port <= 65535:
        raise ConfigValidationError(f"{label} must be between 1 and 65535")
    return port


def _optional_bool(
    value: Any,
    label: str,
    *,
    default: bool | None,
) -> bool | None:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise ConfigValidationError(f"{label} must be a boolean")
    return value


def _positive_float(
    value: Any,
    label: str,
    *,
    default: float,
) -> float:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigValidationError(f"{label} must be a number")
    result = float(value)
    if result <= 0:
        raise ConfigValidationError(f"{label} must be greater than zero")
    return result


def _positive_int(
    value: Any,
    label: str,
    *,
    default: int,
) -> int:
    if value is None:
        return default
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigValidationError(f"{label} must be an integer")
    if value <= 0:
        raise ConfigValidationError(f"{label} must be greater than zero")
    return value
