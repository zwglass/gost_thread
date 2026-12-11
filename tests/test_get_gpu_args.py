import pytest

from gost_thread.base_apis.baseapi_profiles import get_miner_gpu_arguments
from gost_thread.base_utils.paths import PathLayout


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
    config_file = PathLayout().config_file
    print(f"config_file - {config_file!s}")
    gpu_args = get_miner_gpu_arguments(miner=miner, config_file=config_file)
    assert gpu_args == expect_args
