"""Tests for the FastAPI HTTP transport."""

from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from gost_thread.base_apis.baseapi_diagnostics import DiagnosticCommandResult
from gost_thread.base_apis.baseapi_status import (
    DEFAULT_SERVICE_NAMES,
    MiningStatus,
    ServiceStatus,
)
from gost_thread.base_apis.baseapi_switch_profile import (
    ProfileSummary,
    ProfileValidationResult,
)
from gost_thread.http_api import APISettings, create_app


def service_status(name: str) -> ServiceStatus:
    return ServiceStatus(
        name=name,
        load_state="loaded",
        active_state="active",
        sub_state="running",
        unit_file_state="enabled",
        main_pid=123,
    )


def mining_status() -> MiningStatus:
    return MiningStatus(
        services=tuple(
            service_status(name) for name in DEFAULT_SERVICE_NAMES
        ),
        queried_at=datetime(2026, 12, 7, tzinfo=UTC),
    )


class HTTPAPITests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        root = Path(self.temporary.name)
        self.settings = APISettings(
            config_dir=root / "config",
            project_dir=root,
            api_token="test-token",
            timeout=5,
        )
        self.service = mock.Mock()
        self.app = create_app(self.settings, service=self.service)
        self.client = TestClient(self.app)
        self.auth = {"Authorization": "Bearer test-token"}

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def test_health_is_public_and_request_id_is_returned(self) -> None:
        response = self.client.get(
            "/health",
            headers={"X-Request-ID": "request-123"},
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["X-Request-ID"], "request-123")
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["request_id"], "request-123")
        self.assertEqual(payload["data"]["status"], "alive")

    def test_cors_allows_cross_origin_requests_and_preflight(self) -> None:
        response = self.client.get(
            "/health",
            headers={"Origin": "https://frontend.example"},
        )
        preflight = self.client.options(
            "/api/v1/miners/start",
            headers={
                "Origin": "https://frontend.example",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "authorization, content-type",
            },
        )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.headers["Access-Control-Allow-Origin"],
            "*",
        )
        self.assertIn(
            "X-Request-ID",
            response.headers["Access-Control-Expose-Headers"],
        )
        self.assertEqual(preflight.status_code, 200)
        self.assertEqual(
            preflight.headers["Access-Control-Allow-Origin"],
            "*",
        )
        self.assertIn(
            "POST",
            preflight.headers["Access-Control-Allow-Methods"],
        )
        self.assertEqual(
            preflight.headers["Access-Control-Allow-Headers"],
            "authorization, content-type",
        )

    def test_cors_can_restrict_origins(self) -> None:
        settings = APISettings(
            config_dir=self.settings.config_dir,
            project_dir=self.settings.project_dir,
            api_token="test-token",
            cors_origins=("https://allowed.example",),
            timeout=5,
        )
        client = TestClient(create_app(settings, service=self.service))

        allowed = client.get(
            "/health",
            headers={"Origin": "https://allowed.example"},
        )
        denied = client.get(
            "/health",
            headers={"Origin": "https://denied.example"},
        )

        self.assertEqual(
            allowed.headers["Access-Control-Allow-Origin"],
            "https://allowed.example",
        )
        self.assertNotIn("Access-Control-Allow-Origin", denied.headers)

    def test_api_token_is_required_when_configured(self) -> None:
        response = self.client.get("/api/v1/status")

        self.assertEqual(response.status_code, 401)
        self.assertEqual(
            response.headers["WWW-Authenticate"],
            "Bearer",
        )
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["error"]["type"], "HTTPError")

    def test_status_returns_mining_snapshot(self) -> None:
        self.service.status.return_value = mining_status()

        response = self.client.get(
            "/api/v1/status",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["data"]["mining_running"])
        self.assertTrue(payload["data"]["all_services_running"])
        self.service.status.assert_called_once_with(None)

    def test_profiles_list_and_validation_are_wrapped(self) -> None:
        profile = ProfileSummary(
            name="luckypool",
            target_host="pool.example",
            target_port="3333",
            default_miner="srbminer",
            supported_miners=("srbminer",),
        )
        validation = ProfileValidationResult(
            profiles_file=self.settings.config_dir / "config.toml",
            profiles=(profile,),
            issues=(),
        )
        self.service.list_profiles.return_value = (profile,)
        self.service.validate_profiles.return_value = validation

        listed = self.client.get("/api/v1/profiles", headers=self.auth)
        validated = self.client.get(
            "/api/v1/profiles/validate",
            headers=self.auth,
        )

        self.assertEqual(listed.status_code, 200)
        self.assertEqual(listed.json()["data"][0]["name"], "luckypool")
        self.assertEqual(validated.status_code, 200)
        self.assertTrue(validated.json()["data"]["valid"])

    def test_nvidia_command_failure_returns_structured_502(self) -> None:
        result = DiagnosticCommandResult(
            name="nvidia-smi",
            arguments=("nvidia-smi",),
            returncode=127,
            stderr="command not found: nvidia-smi",
        )
        self.service.nvidia_smi.return_value = result

        response = self.client.get(
            "/api/v1/diagnostics/nvidia-smi",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 502)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["returncode"], 127)
        self.assertEqual(
            payload["error"]["type"],
            "DiagnosticCommandError",
        )

    def test_not_installed_restart_maps_to_404(self) -> None:
        self.service.restart_miner.return_value = {
            "status": "not-installed",
            "succeeded": False,
            "message": "pearl-miner.service is not installed",
            "error": "pearl-miner.service is not installed",
        }

        response = self.client.post(
            "/api/v1/miners/restart",
            headers=self.auth,
            json={},
        )

        self.assertEqual(response.status_code, 404)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(payload["data"]["status"], "not-installed")

    def test_install_without_body_selects_all_miners(self) -> None:
        installed = mock.Mock()
        installed.succeeded = True
        installed.to_dict.return_value = {
            "miner_id": "srbminer",
            "status": "installed",
            "succeeded": True,
        }
        self.service.install_miners.return_value = (installed,)

        response = self.client.post(
            "/api/v1/miners/install",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        self.service.install_miners.assert_called_once_with(
            None,
            update=False,
        )

    def test_service_action_can_target_all_gost_units(self) -> None:
        action_result = mock.Mock()
        action_result.succeeded = True
        action_result.to_dict.return_value = {"succeeded": True}
        self.service.manage_service.return_value = (
            action_result,
            action_result,
        )

        response = self.client.post(
            "/api/v1/services/all/restart",
            headers=self.auth,
        )

        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertEqual(len(payload["data"]), 2)
        self.service.manage_service.assert_called_once_with(
            "all",
            "restart",
        )

    def test_request_validation_uses_api_envelope(self) -> None:
        response = self.client.post(
            "/api/v1/miners/start",
            headers=self.auth,
            json={"miner": "srbminer"},
        )

        self.assertEqual(response.status_code, 422)
        payload = response.json()
        self.assertFalse(payload["ok"])
        self.assertEqual(
            payload["error"]["type"],
            "RequestValidationError",
        )

    def test_mutating_operation_returns_409_when_busy(self) -> None:
        lock = self.app.state.api.operation_lock
        lock.acquire()
        try:
            response = self.client.post(
                "/api/v1/miners/stop",
                headers=self.auth,
            )
        finally:
            lock.release()

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json()["error"]["type"],
            "OperationBusyError",
        )
        self.service.stop_miner.assert_not_called()


class APISettingsTests(unittest.TestCase):
    def test_environment_sets_paths_token_and_scope(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = APISettings.from_environment(
                environ={
                    "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                    "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                    "GOST_THREAD_MINERS_DIR": str(root / "miners"),
                    "GOST_THREAD_API_TOKEN": "secret",
                    "GOST_THREAD_CORS_ORIGINS": (
                        "https://admin.example, https://backup.example/"
                    ),
                    "GOST_THREAD_SCOPE": "system",
                    "GOST_THREAD_USE_SUDO": "0",
                },
            )

        self.assertEqual(settings.api_token, "secret")
        self.assertEqual(settings.scope.value, "system")
        self.assertFalse(settings.use_sudo)
        self.assertEqual(settings.miners_dir, (root / "miners").resolve())
        self.assertEqual(
            settings.cors_origins,
            ("https://admin.example", "https://backup.example"),
        )

    def test_environment_can_disable_cors(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = APISettings.from_environment(
                environ={
                    "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                    "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                    "GOST_THREAD_CORS_ORIGINS": "",
                },
            )

        self.assertEqual(settings.cors_origins, ())

    def test_gateway_database_default_comes_from_path_layout(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = APISettings.from_environment(
                environ={
                    "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                    "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                    "GOST_THREAD_STATE_DIR": str(root / "state"),
                    "GOST_THREAD_ROLE": "gateway",
                    "GOST_THREAD_CORS_ORIGINS": "https://app.example",
                },
            )

        self.assertEqual(
            settings.gateway_db,
            (root / "state/gateway.sqlite3").resolve(),
        )

    def test_environment_sets_gateway_identity_configuration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            settings = APISettings.from_environment(
                environ={
                    "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                    "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                    "GOST_THREAD_ROLE": "gateway",
                    "GOST_THREAD_GATEWAY_URL": (
                        "https://10.0.0.20:8766"
                    ),
                    "GOST_THREAD_GATEWAY_DB": str(
                        root / "state/gateway.sqlite3"
                    ),
                    "GOST_THREAD_GATEWAY_SIGNING_KEY": "master-secret",
                    "GOST_THREAD_GATEWAY_ALLOWED_NODE_HOSTS": (
                        "10.0.0.21, 10.0.0.22:8765"
                    ),
                    "GOST_THREAD_GATEWAY_ALLOWED_SOURCES": (
                        "10.0.0.20, 10.1.0.0/24"
                    ),
                    "GOST_THREAD_OIDC_ISSUER": (
                        "https://id.example.com/"
                    ),
                    "GOST_THREAD_OIDC_AUDIENCE": "gost-thread-gateway",
                    "GOST_THREAD_OIDC_REQUIRED_ROLE": "gost-users",
                    "GOST_THREAD_OIDC_REQUIRED_ROLES": (
                        "admin, operator, viewer"
                    ),
                    "GOST_THREAD_OIDC_ROLES_CLAIM": (
                        "realm_access.roles"
                    ),
                    "GOST_THREAD_OIDC_AUTHORIZED_PARTY": (
                        "ai-platform-web"
                    ),
                    "GOST_THREAD_OIDC_SCOPE": (
                        " openid   profile email "
                    ),
                    "GOST_THREAD_OIDC_CLIENT_ID": "gateway-client",
                    "GOST_THREAD_OIDC_CLIENT_SECRET": "client-secret",
                    "GOST_THREAD_OIDC_REDIRECT_URI": (
                        "https://gateway.example/api/v1/gateway/callback"
                    ),
                    "GOST_THREAD_OIDC_POST_LOGOUT_REDIRECT_URI": (
                        "https://app.example/"
                    ),
                    "GOST_THREAD_OIDC_TOKEN_ENDPOINT_AUTH_METHOD": (
                        "client_secret_post"
                    ),
                    "GOST_THREAD_CORS_ORIGINS": "https://app.example",
                    "GOST_THREAD_CORS_ALLOW_CREDENTIALS": "1",
                    "GOST_THREAD_SESSION_COOKIE_NAME": (
                        "__Host-gost_session"
                    ),
                    "GOST_THREAD_SESSION_COOKIE_SECURE": "1",
                    "GOST_THREAD_SESSION_COOKIE_SAME_SITE": "none",
                    "GOST_THREAD_SESSION_TTL_SECONDS": "7200",
                    "GOST_THREAD_SESSION_IDLE_TTL_SECONDS": "900",
                    "GOST_THREAD_SESSION_REFRESH_LEEWAY_SECONDS": "30",
                    "GOST_THREAD_SESSION_ENCRYPTION_KEY": (
                        "session-encryption-key-" + "z" * 32
                    ),
                },
            )

        self.assertEqual(settings.role.value, "gateway")
        self.assertEqual(
            settings.gateway_url,
            "https://10.0.0.20:8766",
        )
        self.assertEqual(
            settings.gateway_db,
            (root / "state/gateway.sqlite3").resolve(),
        )
        self.assertEqual(
            settings.gateway_allowed_node_hosts,
            ("10.0.0.21", "10.0.0.22:8765"),
        )
        self.assertEqual(
            settings.gateway_allowed_sources,
            ("10.0.0.20", "10.1.0.0/24"),
        )
        self.assertEqual(
            settings.oidc_issuer,
            "https://id.example.com",
        )
        self.assertEqual(settings.oidc_required_role, "gost-users")
        self.assertEqual(
            settings.oidc_required_roles,
            ("gost-users", "admin", "operator", "viewer"),
        )
        self.assertEqual(
            settings.oidc_roles_claim,
            "realm_access.roles",
        )
        self.assertEqual(
            settings.oidc_authorized_party,
            "ai-platform-web",
        )
        self.assertEqual(
            settings.oidc_scope,
            "openid profile email",
        )
        self.assertEqual(settings.oidc_client_id, "gateway-client")
        self.assertEqual(settings.oidc_client_secret, "client-secret")
        self.assertEqual(
            settings.oidc_token_endpoint_auth_method,
            "client_secret_post",
        )
        self.assertTrue(settings.cors_allow_credentials)
        self.assertEqual(settings.session_ttl_seconds, 7200)
        self.assertEqual(settings.session_idle_ttl_seconds, 900)
        self.assertTrue(settings.oidc_bff_configured)

    def test_environment_resolves_oidc_ca_bundle_relative_to_config(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            config_dir = root / "config"
            config_dir.mkdir()
            ca_bundle = config_dir / "idp-ca.pem"
            ca_bundle.write_text("test", encoding="utf-8")

            settings = APISettings.from_environment(
                environ={
                    "GOST_THREAD_CONFIG_DIR": str(config_dir),
                    "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                    "GOST_THREAD_OIDC_CA_BUNDLE": "idp-ca.pem",
                },
            )

        self.assertEqual(settings.oidc_ca_bundle, ca_bundle.resolve())

    def test_invalid_gateway_source_is_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            with self.assertRaisesRegex(
                ValueError,
                "invalid gateway source IP or CIDR",
            ):
                APISettings.from_environment(
                    environ={
                        "GOST_THREAD_CONFIG_DIR": str(root / "config"),
                        "GOST_THREAD_PROJECT_DIR": str(root / "project"),
                        "GOST_THREAD_GATEWAY_ALLOWED_SOURCES": (
                            "10.0.0.20,not-an-ip"
                        ),
                    },
                )

    def test_cookie_credentials_configuration_is_validated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            common = {
                "config_dir": root / "config",
                "project_dir": root,
                "role": "gateway",
                "cors_origins": ("https://app.example",),
            }
            with self.assertRaisesRegex(
                ValueError,
                "session_cookie_secure must be true",
            ):
                APISettings(
                    **common,
                    session_cookie_secure=False,
                    session_cookie_same_site="none",
                )
            with self.assertRaisesRegex(ValueError, "must not set a Domain"):
                APISettings(
                    **common,
                    session_cookie_domain="app.example",
                )
            with self.assertRaisesRegex(
                ValueError,
                "explicit origin allowlist",
            ):
                APISettings(
                    config_dir=root / "config",
                    project_dir=root,
                    role="gateway",
                    cors_origins=("*",),
                    cors_allow_credentials=True,
                )


if __name__ == "__main__":
    unittest.main()
