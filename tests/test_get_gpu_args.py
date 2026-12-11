import pytest

from gost_thread.base_apis.baseapi_profiles import get_miner_gpu_arguments
from gost_thread.base_utils.paths import PathLayout


@pytest.mark.parametrize("miner, expect_args", [("wildrig", ("170", "180", "405")), ("onezerominer", ("170", "180", "405")), ])
def test_get_gpu_args(miner, expect_args):
    config_file = PathLayout().config_file
    print(f"config_file - {config_file!s}")
    gpu_args = get_miner_gpu_arguments(miner=miner, config_file=config_file)
    assert gpu_args == expect_args
