"""Tests for advertised HTTP endpoint derivation."""

from __future__ import annotations

import unittest

from gost_thread.base_utils.endpoint import (
    EndpointError,
    derive_advertised_endpoint,
    normalize_http_url,
)


class EndpointTests(unittest.TestCase):
    def test_concrete_listener_address_is_used(self) -> None:
        self.assertEqual(
            derive_advertised_endpoint(
                listen_host="127.0.0.1",
                port=8765,
                tls_enabled=False,
            ),
            "http://127.0.0.1:8765",
        )

    def test_explicit_host_overrides_wildcard_listener(self) -> None:
        self.assertEqual(
            derive_advertised_endpoint(
                listen_host="0.0.0.0",
                port=8765,
                tls_enabled=True,
                advertised_host="10.0.0.21",
            ),
            "https://10.0.0.21:8765",
        )

    def test_ipv6_host_is_bracketed(self) -> None:
        self.assertEqual(
            derive_advertised_endpoint(
                listen_host="::1",
                port=8765,
                tls_enabled=False,
            ),
            "http://[::1]:8765",
        )

    def test_explicit_endpoint_has_priority(self) -> None:
        self.assertEqual(
            derive_advertised_endpoint(
                listen_host="0.0.0.0",
                port=8765,
                tls_enabled=False,
                advertised_host="10.0.0.21",
                advertised_endpoint="https://node.example/thread/",
            ),
            "https://node.example/thread",
        )

    def test_wildcard_without_advertised_host_is_rejected(self) -> None:
        with self.assertRaisesRegex(
            EndpointError,
            "advertised_host is required",
        ):
            derive_advertised_endpoint(
                listen_host="0.0.0.0",
                port=8765,
                tls_enabled=False,
            )

    def test_credentials_and_queries_are_rejected(self) -> None:
        for value in (
            "https://user:pass@node.example:8765",
            "https://node.example:8765?token=x",
        ):
            with self.subTest(value=value):
                with self.assertRaises(EndpointError):
                    normalize_http_url(value, "endpoint")


if __name__ == "__main__":
    unittest.main()
