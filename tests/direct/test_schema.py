"""用官方 SDK 自带的 get_schema (GenVM 部署/Studio 解析合约接口时用的同一份代码) 校验两份合约的 ABI."""
import json
import sys

import pytest


@pytest.mark.parametrize(
    "path,module,expect_ctor,expect_methods",
    [
        ("contracts/claim_arbiter.py", "_contract_claim_arbiter", [], {"open_case", "add_evidence", "resolve", "appeal", "get_case", "get_evidence", "get_case_count", "get_case_id"}),
        ("contracts/banded_price_feed.py", "_contract_banded_price_feed", None, {"add_source", "clear_sources", "update", "get_latest", "get_config", "get_round"}),
    ],
)
def test_sdk_schema(direct_vm, direct_deploy, direct_alice, path, module, expect_ctor, expect_methods):
    direct_vm.sender = direct_alice
    if "feed" in path:
        direct_deploy(path, "BTC/USD", 50, 1000, 300, 2)
    else:
        direct_deploy(path)
    from genlayer.py.get_schema import get_schema

    mod = sys.modules[module]
    cls = [v for v in vars(mod).values() if isinstance(v, type) and getattr(v, "__module__", "") == module and v.__name__[0].isupper() and hasattr(v, "__gl_contract__") or False]
    cls = cls or [getattr(mod, n) for n in ("ClaimArbiter", "BandedPriceFeed") if hasattr(mod, n)]
    schema = get_schema(cls[0])
    print(json.dumps(schema)[:600])
    assert set(schema["methods"]) == expect_methods
    if expect_ctor is not None:
        assert schema["ctor"]["params"] == expect_ctor or schema["ctor"]["params"] == {}
    else:
        assert len(schema["ctor"]["params"]) == 5
