"""Tests for the native legacy profile switch API."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileConfigError,
    UnknownProfileError,
    _EnvState,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class BaseApiSwitchProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.config_dir = self.root / "config"
        self.config_dir.mkdir()
        for name in ("profiles.env", "miners.env", "client.env"):
            shutil.copyfile(PROJECT_ROOT / "configs" / name, self.config_dir / name)

    def tearDown(self) -> None:
        self.temporary.cleanup()

    def api(
        self,
        *,
        restart_services: bool = False,
        manage_krig_redirect: bool = False,
        command_runner: Any | None = None,
    ) -> BaseApiSwitchProfile:
        return BaseApiSwitchProfile(
            config_dir=self.config_dir,
            project_dir=PROJECT_ROOT,
            restart_services=restart_services,
            manage_krig_redirect=manage_krig_redirect,
            command_runner=command_runner,
            environ={},
        )

    def config(self, name: str) -> _EnvState:
        state = _EnvState.from_environment({})
        state.load(self.config_dir / name)
        return state

    def test_switches_profile_and_preserves_extra_arguments(self) -> None:
        result = self.api().switch(
            "alphapool",
            miner="alpha-miner",
            miner_args=("--no-tui", "space ; $(literal)"),
        )

        self.assertTrue(result.succeeded)
        self.assertEqual(result.pool, "alphapool")
        self.assertEqual(result.miner, "alpha-miner")
        self.assertEqual(
            result.local_forward,
            "tcp://127.0.0.1:3333/eu1.alphapool.tech:5566",
        )
        self.assertEqual(result.miner_args[-1], "space ; $(literal)")
        json.dumps(result.to_dict())

        miner = self.config("miner.env")
        self.assertEqual(miner.scalar("ACTIVE_POOL"), "alphapool")
        self.assertEqual(miner.scalar("ACTIVE_MINER"), "alpha-miner")
        self.assertEqual(miner.scalar("MINER_ARG_COUNT"), "10")
        self.assertEqual(
            miner.scalar("MINER_ARG_7"),
            "x;d=262144;mdl=mdl1pgsyjwlla6vaqfp428s2ltf78zhh3kkklx8rmvehxpa6dph8kghrskygxsh",
        )

    def test_repeated_switch_keeps_client_config_stable(self) -> None:
        api = self.api()
        api.switch("alphapool", miner="alpha-miner")
        first = (self.config_dir / "client.env").read_bytes()

        api.switch("alphapool", miner="alpha-miner")

        self.assertEqual((self.config_dir / "client.env").read_bytes(), first)

    def test_polluted_client_quotes_are_normalized(self) -> None:
        client_file = self.config_dir / "client.env"
        client_file.write_text(
            "\n".join(
                (
                    'GOST_BIN="\\\'/bin/sh\\\'"',
                    'GOST_USER="\\\'gostuser\\\'"',
                    'GOST_PASSWORD="\\\'secret\\\'"',
                    "REMOTE_RELAY='relay+tls://gostuser:secret@example:8443'",
                )
            )
            + "\n",
            encoding="utf-8",
        )

        self.api().switch("alphapool", miner="alpha-miner")

        client = self.config("client.env")
        self.assertEqual(client.scalar("GOST_BIN"), "/bin/sh")
        self.assertEqual(client.scalar("GOST_USER"), "gostuser")
        self.assertEqual(client.scalar("GOST_PASSWORD"), "secret")

    def test_custom_argument_array_supports_placeholders_and_empty_values(
        self,
    ) -> None:
        profiles = self.config_dir / "profiles.env"
        with profiles.open("a", encoding="utf-8") as config:
            config.write(
                "\nunset ALPHAPOOL_ALPHA_MINER_ARGS\n"
                "ALPHAPOOL_ALPHA_MINER_ARGS=(\n"
                "  --custom 'space ; $(must-not-run)'\n"
                "  --endpoint '{LOCAL_ADDRESS}/{TARGET_HOST}:{TARGET_PORT}'\n"
                "  ''\n"
                ")\n"
            )

        result = self.api().switch(
            "alphapool",
            miner="alpha-miner",
            miner_args=("{LOCAL_ADDRESS}",),
        )

        self.assertEqual(
            result.miner_args,
            (
                "--custom",
                "space ; $(must-not-run)",
                "--endpoint",
                "127.0.0.1:3333/eu1.alphapool.tech:5566",
                "",
                "{LOCAL_ADDRESS}",
            ),
        )

    def test_rejects_scalar_or_empty_argument_override(self) -> None:
        profiles = self.config_dir / "profiles.env"
        with profiles.open("a", encoding="utf-8") as config:
            config.write(
                "\nunset ALPHAPOOL_ALPHA_MINER_ARGS\n"
                'ALPHAPOOL_ALPHA_MINER_ARGS="--pool localhost"\n'
            )

        with self.assertRaises(ProfileConfigError):
            self.api().switch("alphapool", miner="alpha-miner")

        with profiles.open("a", encoding="utf-8") as config:
            config.write(
                "\nunset ALPHAPOOL_ALPHA_MINER_ARGS\n"
                "ALPHAPOOL_ALPHA_MINER_ARGS=()\n"
            )
        with self.assertRaises(ProfileConfigError):
            self.api().switch("alphapool", miner="alpha-miner")

    def test_legacy_argument_builder_uses_profile_fallbacks(self) -> None:
        profiles = self.config_dir / "profiles.env"
        with profiles.open("a", encoding="utf-8") as config:
            config.write(
                "\nunset ALPHAPOOL_ALPHA_MINER_ARGS\n"
                "ALPHAPOOL_WALLET=legacy-wallet\n"
                "ALPHAPOOL_PASSWORD='legacy password;value'\n"
            )

        result = self.api().switch("alphapool", miner="alpha-miner")

        self.assertEqual(result.miner_args[3], "legacy-wallet")
        self.assertEqual(result.miner_args[7], "legacy password;value")

    def test_krig_endpoint_is_applied_and_missing_settings_are_restored(
        self,
    ) -> None:
        profiles = self.config_dir / "profiles.env"
        lines = [
            line
            for line in profiles.read_text(encoding="utf-8").splitlines()
            if not line.startswith((
                "KRYPTEX_KRIG_MINER_TARGET_HOST=",
                "KRYPTEX_KRIG_MINER_TARGET_PORT=",
            ))
        ]
        profiles.write_text("\n".join(lines) + "\n", encoding="utf-8")

        result = self.api().switch("kryptex", miner="krig-miner")

        self.assertEqual(result.target_host, "prl.kryptex.network")
        self.assertEqual(result.target_port, "8048")
        self.assertEqual(
            result.local_forward,
            "tcp://127.0.0.1:8048/prl.kryptex.network:8048",
        )
        self.assertEqual(
            result.miner_args[1],
            "stratum+ssl://prl.kryptex.network:8048",
        )
        self.assertEqual(
            result.restored_profile_values,
            (
                "KRYPTEX_KRIG_MINER_TARGET_HOST",
                "KRYPTEX_KRIG_MINER_TARGET_PORT",
            ),
        )
        text = profiles.read_text(encoding="utf-8")
        self.assertIn("KRYPTEX_KRIG_MINER_TARGET_HOST=prl.kryptex.network\n", text)
        self.assertIn("KRYPTEX_KRIG_MINER_TARGET_PORT=8048\n", text)

    def test_unknown_and_unsupported_profiles_are_rejected(self) -> None:
        api = self.api()
        with self.assertRaises(UnknownProfileError):
            api.switch("missing")
        with self.assertRaises(UnknownProfileError):
            api.switch("pearlhash", miner="alpha-miner")

    def test_profile_catalog_ignores_miner_specific_endpoint_overrides(self) -> None:
        api = self.api()

        profiles = api.list_profiles()

        names = {profile.name for profile in profiles}
        self.assertIn("kryptex", names)
        self.assertNotIn("kryptex-krig-miner", names)
        self.assertEqual(
            api.get_profile("kryptex").supported_miners,
            ("srbminer", "peakminer", "krig-miner", "onezerominer"),
        )

    def test_profile_validation_is_read_only_and_reports_bad_values(self) -> None:
        profiles_file = self.config_dir / "profiles.env"
        profiles_file.write_text(
            profiles_file.read_text(encoding="utf-8").replace(
                "LUCKYPOOL_TARGET_PORT=3360",
                "LUCKYPOOL_TARGET_PORT=not-a-port",
            ),
            encoding="utf-8",
        )
        before = profiles_file.read_bytes()

        result = self.api().validate_profiles()

        self.assertFalse(result.valid)
        self.assertEqual(result.profiles_file, profiles_file)
        self.assertIn(
            ("luckypool", "target_port"),
            {
                (issue.profile, issue.field)
                for issue in result.issues
            },
        )
        self.assertEqual(profiles_file.read_bytes(), before)

    def test_krig_redirect_receives_target_environment(self) -> None:
        redirect = self.root / "redirect.sh"
        redirect.write_text("#!/bin/sh\n", encoding="utf-8")
        redirect.chmod(0o755)
        calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

        def runner(
            arguments: Any,
            **kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            calls.append((argv, kwargs.get("env")))
            return subprocess.CompletedProcess(argv, 0, "", "")

        api = BaseApiSwitchProfile(
            config_dir=self.config_dir,
            project_dir=PROJECT_ROOT,
            restart_services=False,
            manage_krig_redirect=True,
            krig_redirect_script=redirect,
            command_runner=runner,
            environ={},
        )

        result = api.switch("kryptex", miner="krig-miner")

        self.assertEqual(result.krig_redirect_action, "enable")
        self.assertEqual(calls[0][0], (str(redirect), "enable"))
        self.assertEqual(
            calls[0][1]["KRIG_GOST_POOL_HOST"],
            "prl.kryptex.network",
        )
        self.assertEqual(calls[0][1]["KRIG_GOST_LOCAL_PORT"], "8048")

    def test_missing_profiles_and_miners_files_are_restored(self) -> None:
        (self.config_dir / "profiles.env").unlink()
        (self.config_dir / "miners.env").unlink()

        result = self.api().switch("luckypool")

        self.assertEqual(result.pool, "luckypool")
        self.assertEqual(result.miner, "srbminer")
        self.assertEqual(
            result.restored_config_files,
            (
                self.config_dir / "profiles.env",
                self.config_dir / "miners.env",
            ),
        )


if __name__ == "__main__":
    unittest.main()
