"""直接模式测试的共用工具."""
import pytest


@pytest.fixture
def A():
    """把 direct_* 夹具给出的 bytes 地址转换成 SDK 的 Address 类型 (必须在 direct_deploy 之后调用)."""

    def _wrap(raw):
        from genlayer.py.types import Address

        return raw if isinstance(raw, Address) else Address(raw)

    return _wrap
