"""Tests for generated GOST client endpoints."""

from __future__ import annotations

import unittest

from gost_thread.base_utils.client_endpoints import (
    ClientEndpointError,
    build_client_endpoints,
    parse_server_address,
)


class ClientEndpointTests(unittest.TestCase):
    def test_builds_peryn_onezerominer_endpoints(self) -> None:
        endpoints = build_client_endpoints(
            server="relay.example.com:8443",
            user="gostuser",
            password="CHANGE_ME_PASSWORD",
            target_host="pool.peryn.ai",
            target_port=3333,
        )

        self.assertEqual(endpoints.local_listen, "tcp://127.0.0.1:3333")
        self.assertEqual(
            endpoints.local_forward,
            "tcp://127.0.0.1:3333/pool.peryn.ai:3333",
        )
        self.assertEqual(
            endpoints.remote_relay,
            "relay+tls://gostuser:CHANGE_ME_PASSWORD@"
            "relay.example.com:8443",
        )

    def test_url_encodes_credentials_and_supports_ipv6(self) -> None:
        endpoints = build_client_endpoints(
            server="[2001:db8::10]:8443",
            user="worker@example.com",
            password="p@ss:word",
            target_host="2001:db8::20",
            target_port="3333",
        )

        self.assertEqual(
            endpoints.local_forward,
            "tcp://127.0.0.1:3333/[2001:db8::20]:3333",
        )
        self.assertEqual(
            endpoints.remote_relay,
            "relay+tls://worker%40example.com:p%40ss%3Aword@"
            "[2001:db8::10]:8443",
        )

    def test_rejects_schemes_paths_and_wildcard_hosts(self) -> None:
        for value in (
            "relay+tls://example.com:8443",
            "example.com:8443/path",
            "0.0.0.0:8443",
            "example.com",
            "example.com:0",
        ):
            with self.subTest(value=value):
                with self.assertRaises(ClientEndpointError):
                    parse_server_address(value)


if __name__ == "__main__":
    unittest.main()
