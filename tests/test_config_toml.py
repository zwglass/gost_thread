"""Tests for strict TOML configuration and TOML-only profile switching."""

from __future__ import annotations

import json
import shutil
import tempfile
import tomllib
import unittest
from pathlib import Path

import tomli_w

from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileConfigError,
)
from gost_thread.config import (
    load_app_config,
    load_miner_catalog,
    load_node_auth,
    load_runtime_state,
    node_auth_document,
    redact_document,
    validate_app_document,
)
from gost_thread.http_api import APISettings

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class TomlConfigurationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.config_file = self.root / "config.toml"
        self.miners_file = self.root / "miners.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.config_file,
        )
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            self.miners_file,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_loads_pathless_config_and_catalog(self) -> None:
        config = load_app_config(self.config_file)
        catalog = load_miner_catalog(self.miners_file)

        self.assertEqual(config.default_pool, "peryn")
        self.assertEqual(
            config.client.server,
            "YOUR_SERVER_IP_OR_DOMAIN:8443",
        )
        self.assertEqual(len(config.profiles), 7)
        self.assertEqual(len(catalog.miners), 8)
        self.assertEqual(
            set(config.document["profiles"]["kryptex"]),
            {"target_host", "target_port"},
        )
        self.assertNotIn("paths", config.document)
        self.assertNotIn("bin", config.document["gost"]["server"])
        self.assertNotIn("binary", catalog.document["miners"][0])
        self.assertNotIn("workdir", catalog.document["miners"][0])

    def test_loads_api_runtime_settings_from_toml(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"].update(
            {
                "log_level": "debug",
                "access_log": False,
                "use_sudo": False,
                "systemctl": "/usr/bin/systemctl",
                "timeout": 45,
                "signature_max_age": 30,
                "cors_origins": ["https://app.example"],
                "cors_allow_credentials": True,
            }
        )
        document["api"]["gateway"].update(
            {
                "enabled": True,
                "host": "0.0.0.0",
                "port": 8766,
                "ssl_certfile": "tls/fullchain.pem",
                "ssl_keyfile": "tls/key.pem",
                "public_url": "https://gateway.example.com",
                "status_poll_seconds": 15,
                "signing_key": "x" * 32,
                "allowed_node_hosts": ["10.0.0.21", "10.0.0.22:8765"],
            }
        )
        document["api"]["gateway"]["oidc"].update(
            {
                "issuer": "https://id.example.com/realms/main",
                "audience": "gost-thread-gateway",
                "ca_bundle": "tls/keycloak-ca.pem",
                "required_roles": ["admin", "operator"],
                "scope": "openid profile email offline_access",
                "client_id": "gateway-client",
                "client_secret": "client-secret-value",
                "redirect_uri": (
                    "https://gateway.example.com/api/v1/gateway/callback"
                ),
                "post_logout_redirect_uri": "https://app.example/",
                "token_endpoint_auth_method": "client_secret_basic",
            }
        )
        document["api"]["gateway"]["session"].update(
            {
                "cookie_name": "__Host-gost_session",
                "cookie_secure": True,
                "cookie_same_site": "none",
                "ttl_seconds": 7200,
                "idle_ttl_seconds": 900,
                "refresh_leeway_seconds": 30,
                "encryption_key": "session-encryption-key-" + "z" * 32,
            }
        )
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8765,
                "gateway_url": "https://gateway.example.com",
                "advertised_endpoint": "https://10.0.0.21:8765",
                "allowed_gateway_sources": ["127.0.0.1"],
            }
        )
        document["api"]["enrollment"]["code"] = (
            "shared-bootstrap-key-" + "y" * 32
        )
        self.config_file.write_text(
            tomli_w.dumps(document),
            encoding="utf-8",
        )

        config = load_app_config(self.config_file)

        self.assertEqual(config.api.gateway.host, "0.0.0.0")
        self.assertEqual(config.api.gateway.port, 8766)
        self.assertEqual(config.api.log_level, "debug")
        self.assertFalse(config.api.access_log)
        self.assertEqual(
            config.api.gateway.ssl_certfile,
            "tls/fullchain.pem",
        )
        self.assertEqual(config.api.gateway.ssl_keyfile, "tls/key.pem")
        self.assertTrue(config.api.gateway.enabled)
        self.assertFalse(config.api.use_sudo)
        self.assertEqual(config.api.systemctl, "/usr/bin/systemctl")
        self.assertEqual(config.api.timeout, 45)
        self.assertEqual(config.api.signature_max_age, 30)
        self.assertEqual(
            config.api.cors_origins,
            ("https://app.example",),
        )
        self.assertTrue(config.api.cors_allow_credentials)
        self.assertEqual(
            config.api.oidc.required_roles,
            ("admin", "operator"),
        )
        self.assertEqual(
            config.api.oidc.scope,
            "openid profile email offline_access",
        )
        self.assertEqual(config.api.oidc.client_id, "gateway-client")
        self.assertEqual(
            config.api.oidc.ca_bundle,
            "tls/keycloak-ca.pem",
        )
        self.assertEqual(
            config.api.oidc.token_endpoint_auth_method,
            "client_secret_basic",
        )
        self.assertEqual(
            config.api.gateway.allowed_node_hosts,
            ("10.0.0.21", "10.0.0.22:8765"),
        )
        self.assertEqual(
            config.api.gateway.advertised_endpoint,
            "https://10.0.0.21:8765",
        )
        self.assertEqual(config.api.gateway.status_poll_seconds, 15)
        self.assertEqual(config.api.gateway.session.ttl_seconds, 7200)
        self.assertEqual(
            config.api.gateway.session.idle_ttl_seconds,
            900,
        )
        self.assertEqual(
            config.api.gateway.allowed_gateway_sources,
            ("127.0.0.1",),
        )
        self.assertTrue(config.api.node.enabled)
        self.assertEqual(
            config.api.node.gateway_url,
            "https://gateway.example.com",
        )
        self.assertEqual(
            config.api.enrollment.code,
            "shared-bootstrap-key-" + "y" * 32,
        )
        shown = json.dumps(redact_document(config.document))
        self.assertNotIn("x" * 32, shown)
        self.assertNotIn("shared-bootstrap-key", shown)
        self.assertNotIn("client-secret-value", shown)
        self.assertNotIn("session-encryption-key", shown)

    def test_tls_certificate_and_key_must_be_configured_together(self) -> None:
        document = tomllib.loads(
            self.config_file.read_text(encoding="utf-8")
        )
        document["api"]["node"]["ssl_certfile"] = "tls/fullchain.pem"

        with self.assertRaisesRegex(
            ValueError,
            "node.ssl_certfile and .*node.ssl_keyfile",
        ):
            validate_app_document(document)

    def test_one_config_builds_independent_node_and_gateway_settings(
        self,
    ) -> None:
        document = tomllib.loads(
            self.config_file.read_text(encoding="utf-8")
        )
        document["api"]["node"].update(
            {
                "enabled": True,
                "host": "127.0.0.1",
                "port": 8765,
                "gateway_url": "https://gateway.example:8766",
                "advertised_endpoint": "",
            }
        )
        document["api"]["gateway"].update(
            {
                "enabled": True,
                "host": "0.0.0.0",
                "port": 8766,
                "ssl_certfile": "",
                "ssl_keyfile": "",
            }
        )
        document["api"]["gateway"]["oidc"]["ca_bundle"] = ""
        document["api"]["enrollment"]["code"] = "shared-" + "x" * 32
        config = validate_app_document(document)

        node = APISettings.from_config(
            config.api,
            role="node",
            config_dir=self.root,
        )
        gateway = APISettings.from_config(
            config.api,
            role="gateway",
            config_dir=self.root,
        )

        self.assertEqual(node.role.value, "node")
        self.assertEqual((node.host, node.port), ("127.0.0.1", 8765))
        self.assertEqual(
            node.gateway_advertised_endpoint,
            "http://127.0.0.1:8765",
        )
        self.assertEqual(gateway.role.value, "gateway")
        self.assertEqual((gateway.host, gateway.port), ("0.0.0.0", 8766))

    def test_api_runtime_paths_are_rejected(self) -> None:
        for key, value in (
            ("gateway_db", "/tmp/gateway.sqlite3"),
            ("scope", "system"),
        ):
            with self.subTest(key=key):
                document = tomllib.loads(
                    self.config_file.read_text(encoding="utf-8")
                )
                document["api"][key] = value

                with self.assertRaisesRegex(ValueError, "must not configure"):
                    validate_app_document(document)

    def test_node_authentication_uses_a_separate_toml_file(self) -> None:
        auth_file = self.root / "node-auth.toml"
        auth_file.write_text(
            tomli_w.dumps(
                node_auth_document(
                    gateway_url="https://gateway.example.com:8766",
                    node_id="node-123",
                    signing_key="derived-secret",
                )
            ),
            encoding="utf-8",
        )

        auth = load_node_auth(auth_file)

        self.assertEqual(auth.gateway_url, "https://gateway.example.com:8766")
        self.assertEqual(auth.node_id, "node-123")
        self.assertEqual(auth.signing_key, "derived-secret")
        self.assertNotIn(
            "derived-secret",
            json.dumps(redact_document(auth.document)),
        )

    def test_api_node_section_rejects_node_credentials(self) -> None:
        document = tomllib.loads(self.config_file.read_text(encoding="utf-8"))
        document["api"]["node"] = {
            "id": "node-123",
            "signing_key": "derived-secret",
        }

        with self.assertRaisesRegex(ValueError, "node-auth.toml"):
            validate_app_document(document)

    def test_redaction_masks_secrets_and_sensitive_arguments(self) -> None:
        document = load_app_config(self.config_file).document

        rendered = json.dumps(redact_document(document))

        self.assertNotIn("CHANGE_ME_PASSWORD", rendered)
        self.assertNotIn("prl1p22", rendered)
        self.assertNotIn("x;d=262144", rendered)
        self.assertIn("***", rendered)

    def test_generated_client_endpoint_fields_are_rejected(self) -> None:
        for field, value in (
            ("local_forward", "tcp://127.0.0.1:3333/pool:3333"),
            ("remote_relay", "relay+tls://user:pass@server:8443"),
        ):
            with self.subTest(field=field):
                document = tomllib.loads(
                    self.config_file.read_text(encoding="utf-8")
                )
                document["gost"]["client"][field] = value

                with self.assertRaisesRegex(
                    ValueError,
                    rf"generated fields: {field}",
                ):
                    validate_app_document(document)

        document = tomllib.loads(
            self.config_file.read_text(encoding="utf-8")
        )
        document["profile_defaults"]["local_listen"] = (
            "tcp://127.0.0.1:3333"
        )
        with self.assertRaisesRegex(
            ValueError,
            "generated fields: local_listen",
        ):
            validate_app_document(document)

    def test_client_server_is_required_and_must_be_host_port(self) -> None:
        document = tomllib.loads(
            self.config_file.read_text(encoding="utf-8")
        )
        del document["gost"]["client"]["server"]
        with self.assertRaisesRegex(ValueError, "client.server must not be empty"):
            validate_app_document(document)

        document["gost"]["client"]["server"] = (
            "relay+tls://relay.example.com:8443"
        )
        with self.assertRaisesRegex(ValueError, "without a URL scheme"):
            validate_app_document(document)

    def test_runtime_paths_in_toml_are_rejected(self) -> None:
        document = {
            "schema_version": 1,
            "gost": {
                "server": {
                    "bin": "/usr/local/bin/gost",
                    "listen": "relay+tls://example:8443",
                },
                "client": {
                    "local_forward": "tcp://127.0.0.1:3333/pool:3333",
                    "remote_relay": "relay+tls://example:8443",
                },
            },
            "profile_defaults": {
                "default_pool": "pool",
                "local_listen": "tcp://127.0.0.1:3333",
                "worker_name": "worker",
            },
            "profiles": {
                "pool": {
                    "target_host": "pool.example",
                    "target_port": 3333,
                }
            },
        }

        with self.assertRaisesRegex(ValueError, "must not configure"):
            validate_app_document(document)

    def test_miner_paths_in_toml_are_rejected(self) -> None:
        self.miners_file.write_text(
            tomli_w.dumps(
                {
                    "schema_version": 1,
                    "miners": [
                        {
                            "id": "srbminer",
                            "source": "github",
                            "install_type": "archive-dir",
                            "binary_name": "SRBMiner-MULTI",
                            "binary": "/tmp/SRBMiner-MULTI",
                            "workdir": "/tmp",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ValueError, "must not configure"):
            load_miner_catalog(self.miners_file)

    def test_code_owned_profile_fields_in_toml_are_rejected(self) -> None:
        document = {
            "schema_version": 1,
            "gost": {
                "server": {"listen": "relay+tls://example:8443"},
                "client": {
                    "server": "example:8443",
                },
            },
            "profile_defaults": {
                "default_pool": "luckypool",
                "worker_name": "worker",
            },
            "profiles": {
                "luckypool": {
                    "target_host": "pool.example",
                    "target_port": 3333,
                    "default_miner": "srbminer",
                }
            },
        }

        with self.assertRaisesRegex(ValueError, "default_miner"):
            validate_app_document(document)


class TomlProfileSwitchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.root / "config.toml",
        )
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            self.root / "miners.toml",
        )
        self.runtime_file = self.root / "runtime.toml"
        self.api = BaseApiSwitchProfile(
            config_dir=self.root,
            project_dir=PROJECT_ROOT,
            restart_services=False,
            manage_krig_redirect=False,
            environ={},
            require_root=False,
        )

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_lists_and_switches_from_toml(self) -> None:
        names = {profile.name for profile in self.api.list_profiles()}
        self.assertEqual(
            names,
            {
                "alphapool",
                "herominers",
                "kryptex",
                "luckypool",
                "pearlfortune",
                "pearlhash",
                "peryn",
            },
        )

        result = self.api.switch(
            "alphapool",
            miner="alpha-miner",
            miner_args=("space ; $(literal)", ""),
        )

        runtime = load_runtime_state(self.runtime_file)
        self.assertEqual(runtime.active_pool, "alphapool")
        self.assertEqual(runtime.active_miner, "alpha-miner")
        self.assertEqual(runtime.miner_args[-2:], ("space ; $(literal)", ""))
        self.assertEqual(result.client_config_file, self.root / "config.toml")
        self.assertEqual(result.miner_config_file, self.runtime_file)

    def test_switch_generates_peryn_onezerominer_endpoints(self) -> None:
        config_before = self.root.joinpath("config.toml").read_bytes()
        result = self.api.switch("peryn", miner="onezerominer")

        runtime = load_runtime_state(self.runtime_file)
        self.assertEqual(
            self.root.joinpath("config.toml").read_bytes(),
            config_before,
        )
        self.assertEqual(
            result.local_forward,
            "tcp://127.0.0.1:3333/pool.peryn.ai:3333",
        )
        self.assertEqual(
            runtime.client_local_forward,
            "tcp://127.0.0.1:3333/pool.peryn.ai:3333",
        )
        self.assertEqual(
            runtime.client_remote_relay,
            "relay+tls://gostuser:CHANGE_ME_PASSWORD@"
            "YOUR_SERVER_IP_OR_DOMAIN:8443",
        )
        self.assertEqual(
            runtime.miner_pool,
            "tcp://127.0.0.1:3333",
        )

    def test_runtime_is_generated_outside_source_config_directory(self) -> None:
        self.root.joinpath("config.toml").write_text(
            self.root.joinpath("config.toml").read_text(
                encoding="utf-8"
            ).replace(
                'server = "YOUR_SERVER_IP_OR_DOMAIN:8443"',
                'server = "relay.example.test:9443"',
            ),
            encoding="utf-8",
        )
        runtime_file = self.root / "platform-config/runtime.toml"
        api = BaseApiSwitchProfile(
            config_dir=self.root,
            project_dir=PROJECT_ROOT,
            runtime_file=runtime_file,
            restart_services=False,
            manage_krig_redirect=False,
            environ={},
            require_root=False,
        )

        result = api.switch("peryn", miner="onezerominer")

        runtime = load_runtime_state(runtime_file)
        self.assertTrue(runtime_file.is_file())
        self.assertFalse((self.root / "runtime.toml").exists())
        self.assertEqual(runtime.active_pool, "peryn")
        self.assertEqual(runtime.active_miner, "onezerominer")
        self.assertEqual(
            runtime.client_local_forward,
            "tcp://127.0.0.1:3333/pool.peryn.ai:3333",
        )
        self.assertIn(
            "@relay.example.test:9443",
            runtime.client_remote_relay,
        )
        self.assertIn(
            "prl1p22pq5hnskyrpysvtx8yqayq8vurrrfu0jzmyeqtjxs7r75k8jvuqpqspma",
            runtime.miner_args,
        )
        self.assertEqual(result.miner_config_file, runtime_file)

    def test_requires_config_toml_without_env_fallback(self) -> None:
        (self.root / "config.toml").unlink()

        with self.assertRaisesRegex(ProfileConfigError, "config.toml"):
            self.api.list_profiles()

    def test_krig_override_is_code_owned(self) -> None:
        result = self.api.switch("kryptex", miner="krig-miner")

        self.assertEqual(result.target_host, "prl.kryptex.network")
        self.assertEqual(result.target_port, "8048")
        self.assertEqual(
            result.local_forward,
            "tcp://127.0.0.1:8048/prl.kryptex.network:8048",
        )


if __name__ == "__main__":
    unittest.main()
