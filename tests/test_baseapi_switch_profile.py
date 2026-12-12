"""Tests for the TOML-only native profile switch API."""

from __future__ import annotations

import json
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from gost_thread.base_apis.baseapi_switch_profile import (
    BaseApiSwitchProfile,
    ProfileConfigError,
    UnknownProfileError,
)
from gost_thread.config import load_runtime_state

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class BaseApiSwitchProfileTests(unittest.TestCase):
    def setUp(self) -> None:
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name).resolve()
        self.config_file = self.root / "config.toml"
        shutil.copyfile(
            PROJECT_ROOT / "configs/config.example.toml",
            self.config_file,
        )
        shutil.copyfile(
            PROJECT_ROOT / "configs/miners.example.toml",
            self.root / "miners.toml",
        )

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
            config_dir=self.root,
            project_dir=PROJECT_ROOT,
            restart_services=restart_services,
            manage_krig_redirect=manage_krig_redirect,
            command_runner=command_runner,
            environ={},
            require_root=False,
        )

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
        self.assertEqual(result.miner_args[-2:], (
            "--no-tui",
            "space ; $(literal)",
        ))
        runtime = load_runtime_state(self.root / "runtime.toml")
        self.assertEqual(runtime.active_pool, "alphapool")
        self.assertEqual(runtime.active_miner, "alpha-miner")
        json.dumps(result.to_dict())

    def test_repeated_switch_is_stable(self) -> None:
        api = self.api()
        api.switch("alphapool", miner="alpha-miner")
        first = (self.root / "runtime.toml").read_bytes()

        api.switch("alphapool", miner="alpha-miner")

        self.assertEqual((self.root / "runtime.toml").read_bytes(), first)

    def test_user_can_override_pool_target_endpoint(self) -> None:
        self.config_file.write_text(
            self.config_file.read_text(encoding="utf-8").replace(
                "eu1.alphapool.tech",
                "changed.example.tech",
            ),
            encoding="utf-8",
        )

        result = self.api().switch("alphapool", miner="alpha-miner")

        self.assertEqual(result.target_host, "changed.example.tech")
        self.assertIn("changed.example.tech:5566", result.local_forward)

    def test_unknown_and_unsupported_profiles_are_rejected(self) -> None:
        api = self.api()
        with self.assertRaises(UnknownProfileError):
            api.switch("missing")
        with self.assertRaises(UnknownProfileError):
            api.switch("pearlhash", miner="alpha-miner")

    def test_profile_catalog_comes_from_code_not_env(self) -> None:
        api = self.api()

        profiles = api.list_profiles()

        names = {profile.name for profile in profiles}
        self.assertEqual(len(names), 7)
        self.assertEqual(
            api.get_profile("kryptex").supported_miners,
            ("srbminer", "peakminer", "krig-miner", "onezerominer"),
        )

    def test_missing_config_toml_has_no_profiles_env_fallback(self) -> None:
        self.config_file.unlink()
        (self.root / "profiles.env").write_text(
            "DEFAULT_POOL=luckypool\n",
            encoding="utf-8",
        )

        with self.assertRaisesRegex(ProfileConfigError, "config.toml"):
            self.api().list_profiles()

    def test_krig_redirect_receives_code_owned_target(self) -> None:
        redirect = self.root / "redirect.sh"
        redirect.write_text("#!/bin/sh\n", encoding="utf-8")
        redirect.chmod(0o755)
        calls: list[tuple[tuple[str, ...], dict[str, str] | None]] = []

        def runner(
            arguments: Any,
            *,
            timeout: float,
            env: dict[str, str] | None = None,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            calls.append((argv, env))
            return subprocess.CompletedProcess(argv, 0, "", "")

        api = BaseApiSwitchProfile(
            config_dir=self.root,
            project_dir=PROJECT_ROOT,
            restart_services=False,
            manage_krig_redirect=True,
            krig_redirect_script=redirect,
            command_runner=runner,
            environ={},
            require_root=False,
        )

        result = api.switch("kryptex", miner="krig-miner")

        self.assertEqual(result.krig_redirect_action, "enable")
        redirect_call = calls[-1]
        self.assertEqual(redirect_call[0], (str(redirect), "enable"))
        self.assertEqual(
            redirect_call[1]["KRIG_GOST_POOL_HOST"],
            "prl.kryptex.network",
        )
        self.assertEqual(redirect_call[1]["KRIG_GOST_LOCAL_PORT"], "8048")

    def test_krig_miner_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "kryptex",
            miner="krig-miner",
        )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--gpu-cclock",
                "1700",
                "--gpu-coffset",
                "180",
                "--gpu-mclock",
                "405",
            ),
        )

    def test_krig_miner_omits_gpu_clock_arguments_without_gpu_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 4090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "kryptex",
            miner="krig-miner",
        )

        self.assertNotIn("--gpu-cclock", result.miner_args)
        self.assertNotIn("--gpu-coffset", result.miner_args)
        self.assertNotIn("--gpu-mclock", result.miner_args)

    def test_mhminer_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "peryn",
            miner="mhminer",
        )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--cclk",
                "1700",
                "--coff",
                "180",
                "--mclk",
                "405",
            ),
        )

    def test_onezerominer_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "peryn",
            miner="onezerominer",
        )

        self.assertEqual(result.miner_args[:2], ("--algo", "pearlhash"))
        self.assertEqual(result.miner_args.count("--cclk"), 1)
        self.assertEqual(result.miner_args.count("--coff"), 1)
        self.assertEqual(result.miner_args.count("--mclk"), 1)
        self.assertNotIn("--vcore-target", result.miner_args)
        self.assertEqual(
            result.miner_args[-6:],
            (
                "--cclk",
                "1700",
                "--coff",
                "180",
                "--mclk",
                "405",
            ),
        )

    def test_peakminer_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "herominers",
            miner="peakminer",
        )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--gpu-lcore",
                "1700",
                "--gpu-core",
                "180",
                "--gpu-lmem",
                "405",
            ),
        )

    def test_srbminer_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "luckypool",
            miner="srbminer",
        )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--gpu-cclock0",
                "1700",
                "--gpu-coffset0",
                "180",
                "--gpu-mclock0",
                "405",
            ),
        )

    def test_wildrig_adds_gpu_clock_arguments_from_matching_config(
        self,
    ) -> None:
        def runner(
            arguments: Any,
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        result = self.api(command_runner=runner).switch(
            "pearlhash",
            miner="wildrig",
        )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--gpu-core-clock",
                "1700",
                "--gpu-core-offset",
                "180",
                "--gpu-memory-clock",
                "405",
            ),
        )

    def test_default_command_runner_captures_gpu_output(self) -> None:
        calls: list[tuple[tuple[str, ...], dict[str, Any]]] = []

        def runner(
            arguments: Any,
            **kwargs: Any,
        ) -> subprocess.CompletedProcess[str]:
            argv = tuple(arguments)
            calls.append((argv, kwargs))
            return subprocess.CompletedProcess(
                argv,
                0,
                "NVIDIA GeForce RTX 3090\n",
                "",
            )

        with mock.patch(
            "gost_thread.base_utils.nvidia_gpu_status.subprocess.run",
            side_effect=runner,
        ):
            result = self.api().switch(
                "pearlhash",
                miner="wildrig",
            )

        self.assertEqual(
            result.miner_args[-6:],
            (
                "--gpu-core-clock",
                "1700",
                "--gpu-core-offset",
                "180",
                "--gpu-memory-clock",
                "405",
            ),
        )
        self.assertEqual(len(calls), 1)
        self.assertTrue(calls[0][1]["capture_output"])
        self.assertTrue(calls[0][1]["text"])


if __name__ == "__main__":
    unittest.main()
