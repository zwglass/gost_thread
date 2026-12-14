"""HTTP endpoint normalization and advertised URL derivation."""

from __future__ import annotations

from urllib.parse import urlsplit, urlunsplit


class EndpointError(ValueError):
    """Raised when an HTTP endpoint cannot be normalized or derived."""


def normalize_http_url(value: str, label: str) -> str:
    """Return a normalized HTTP(S) URL without credentials/query/fragment."""

    normalized = value.strip().rstrip("/")
    parsed = urlsplit(normalized)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise EndpointError(f"{label} must be an HTTP or HTTPS URL")
    if parsed.username is not None or parsed.password is not None:
        raise EndpointError(f"{label} must not contain credentials")
    if parsed.query or parsed.fragment:
        raise EndpointError(f"{label} must not contain a query or fragment")
    try:
        parsed.port
    except ValueError as exc:
        raise EndpointError(f"{label} contains an invalid port") from exc
    return normalized


def derive_advertised_endpoint(
    *,
    listen_host: str,
    port: int,
    tls_enabled: bool,
    advertised_host: str = "",
    advertised_endpoint: str = "",
) -> str:
    """Derive the endpoint a peer should use for this HTTP API."""

    if advertised_endpoint.strip():
        return normalize_http_url(
            advertised_endpoint,
            "api.node.advertised_endpoint",
        )
    if not 1 <= port <= 65535:
        raise EndpointError("api.node.port must be between 1 and 65535")

    selected_host = advertised_host.strip() or listen_host.strip()
    if not selected_host:
        raise EndpointError(
            "api.node.advertised_host is required when the listener host "
            "is not configured"
        )
    if (
        "://" in selected_host
        or "/" in selected_host
        or "?" in selected_host
        or "#" in selected_host
    ):
        raise EndpointError(
            "api.node.advertised_host must be a host name or IP address"
        )
    if selected_host in {"0.0.0.0", "::", "[::]"}:
        raise EndpointError(
            "api.node.advertised_host is required when api.node.host "
            "is a wildcard address"
        )
    if selected_host.startswith("[") and selected_host.endswith("]"):
        selected_host = selected_host[1:-1]
    authority_host = (
        f"[{selected_host}]" if ":" in selected_host else selected_host
    )
    scheme = "https" if tls_enabled else "http"
    return normalize_http_url(
        urlunsplit((scheme, f"{authority_host}:{port}", "", "", "")),
        "api.node.advertised_endpoint",
    )
