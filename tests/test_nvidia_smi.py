import subprocess

import pytest

from gost_thread.base_utils.nvidia_gpu_status import NvidiaGPUStatus


class TestNvidiasmi:
    """Test nvidia-smi command"""

    @pytest.mark.parametrize(
        "output,expected",
        [
            ("NVIDIA GeForce RTX 3090\n", "NVIDIA GeForce RTX 3090"),
            (
                "NVIDIA GeForce RTX 5070 Ti\nNVIDIA GeForce RTX 3090\n",
                "NVIDIA GeForce RTX 5070 Ti",
            ),
        ],
    )
    def test_nvidia_gpu_name(self, output: str, expected: str) -> None:
        def command_runner(arguments, *, timeout, env=None):
            return subprocess.CompletedProcess(arguments, 0, output, "")

        cls_nv_gpu_status = NvidiaGPUStatus(command_runner=command_runner)
        gpu_names = cls_nv_gpu_status.get_gpu_names()
        assert isinstance(gpu_names, tuple)
        assert len(gpu_names) > 0
        assert gpu_names[0] == expected
