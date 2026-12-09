import pytest

from gost_thread.base_utils.nvidia_gpu_status import NvidiaGPUStatus


class TestNvidiasmi:
    """Test nvidia-smi command"""

    @pytest.mark.parametrize("expected", [("rtx3090", "rtx_5070", ), ("rtx_5070ti", )])
    def test_nvidia_gpu_name(self, expected:tuple):
        cls_nv_gpu_status = NvidiaGPUStatus()
        gpu_names = cls_nv_gpu_status.get_gpu_names()
        assert isinstance(gpu_names, tuple)
        assert len(gpu_names) > 0
        assert len(gpu_names) == 0
        assert gpu_names[0] in expected
