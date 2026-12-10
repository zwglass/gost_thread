"""Generate the runtime endpoints used by the GOST client."""

from __future__ import annotations

from dataclasses import dataclass
from urllib.parse import quote

DEFAULT_LOCAL_LISTEN_PORT = 3333


class ClientEndpointError(ValueError):
    """Raised when client endpoint inputs cannot form valid GOST addresses."""


@dataclass(frozen=True, slots=True)
class ClientEndpoints:
    local_address: str
    local_listen: str
    local_forward: str
    remote_relay: str


def parse_server_address(
    value: str,
    *,
    label: str = "gost.client.server",
) -> tuple[str, int]:
    """Parse a host:port value used by the client to reach its relay server."""

    text = value.strip()
    if not text:
        raise ClientEndpointError(f"{label} must not be empty")
    if "://" in text:
        raise ClientEndpointError(
            f"{label} must be host:port without a URL scheme"
        )
    if any(character.isspace() for character in text):
        raise ClientEndpointError(f"{label} must not contain whitespace")
    if any(character in text for character in "/@?#"):
        raise ClientEndpointError(
            f"{label} must contain only a host and port"
        )

    if text.startswith("["):
        closing = text.find("]")
        if closing < 0:
            raise ClientEndpointError(
                f"{label} contains an unterminated IPv6 address"
            )
        host = text[1:closing]
        remainder = text[closing + 1 :]
        if not remainder.startswith(":"):
            raise ClientEndpointError(
                f"{label} must include a port after the IPv6 address"
            )
        port_text = remainder[1:]
    else:
        if text.count(":") != 1:
            raise ClientEndpointError(
                f"{label} must use host:port; bracket IPv6 addresses"
            )
        host, port_text = text.rsplit(":", 1)

    if not host:
        raise ClientEndpointError(f"{label} host must not be empty")
    if host in {"0.0.0.0", "::", "*"}:
        raise ClientEndpointError(
            f"{label} must use an address the client can connect to"
        )
    try:
        port = int(port_text)
    except ValueError as exc:
        raise ClientEndpointError(
            f"{label} port must be an integer"
        ) from exc
    if not 1 <= port <= 65535:
        raise ClientEndpointError(
            f"{label} port must be between 1 and 65535"
        )
    return host, port


def build_client_endpoints(
    *,
    server: str,
    user: str,
    password: str,
    target_host: str,
    target_port: int | str,
    local_port: int = DEFAULT_LOCAL_LISTEN_PORT,
) -> ClientEndpoints:
    """Build all generated GOST client endpoint fields."""

    server_host, server_port = parse_server_address(server)
    target_host = target_host.strip()
    if not target_host:
        raise ClientEndpointError("profile target_host must not be empty")
    if any(character.isspace() for character in target_host):
        raise ClientEndpointError(
            "profile target_host must not contain whitespace"
        )
    try:
        target_port_number = int(target_port)
    except (TypeError, ValueError) as exc:
        raise ClientEndpointError(
            "profile target_port must be an integer"
        ) from exc
    if not 1 <= target_port_number <= 65535:
        raise ClientEndpointError(
            "profile target_port must be between 1 and 65535"
        )
    if not 1 <= local_port <= 65535:
        raise ClientEndpointError("local listen port must be between 1 and 65535")

    local_address = f"127.0.0.1:{local_port}"
    local_listen = f"tcp://{local_address}"
    local_forward = (
        f"{local_listen}/"
        f"{_format_authority_host(target_host)}:{target_port_number}"
    )
    credentials = ""
    if user or password:
        credentials = (
            f"{quote(user, safe='')}:"
            f"{quote(password, safe='')}@"
        )
    remote_relay = (
        f"relay+tls://{credentials}"
        f"{_format_authority_host(server_host)}:{server_port}"
    )
    return ClientEndpoints(
        local_address=local_address,
        local_listen=local_listen,
        local_forward=local_forward,
        remote_relay=remote_relay,
    )


def _format_authority_host(host: str) -> str:
    return f"[{host}]" if ":" in host and not host.startswith("[") else host
