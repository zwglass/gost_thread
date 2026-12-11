import subprocess
from pathlib import Path

import pytest

from gost_thread.base_apis.baseapi_profiles import get_miner_gpu_arguments

PROJECT_ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize(
    "miner, expect_args",
    [
        (
            "wildrig",
            (
                "--gpu-core-clock", "1700",
                "--gpu-core-offset", "180",
                "--gpu-memory-clock", "405",
            ),
        ),
        (
            "onezerominer",
            (
                "--cclk", "1700",
                "--coff", "180",
                "--mclk", "405",
            ),
        ),
    ],
)
def test_get_gpu_args(miner, expect_args):
    def command_runner(arguments, *, timeout, env=None):
        return subprocess.CompletedProcess(
            arguments,
            0,
            "NVIDIA GeForce RTX 3090\n",
            "",
        )

    gpu_args = get_miner_gpu_arguments(
        miner=miner,
        config_file=PROJECT_ROOT / "configs/config.example.toml",
        command_runner=command_runner,
    )
    assert gpu_args == expect_args
