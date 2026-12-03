"""BandedPriceFeed 直接模式测试 (web 全部 mock)."""
import json

import pytest

CONTRACT = "contracts/banded_price_feed.py"
SRC_A = "https://api.alpha-prices.com/v1/spot||data.amount"
SRC_B = "https://api.beta-prices.io/quote||price.usd"
SRC_C = "https://api.gamma-prices.net/t||result.0.last"


def mock_prices(vm, a, b, c=None):
    vm.clear_mocks()
    vm.mock_web(r".*alpha-prices.*", {"status": 200, "body": json.dumps({"data": {"amount": a}})})
    vm.mock_web(r".*beta-prices.*", {"status": 200, "body": json.dumps({"price": {"usd": b}})})
    if c is not None:
        vm.mock_web(r".*gamma-prices.*", {"status": 200, "body": json.dumps({"result": [{"last": c}]})})


@pytest.fixture
def feed(direct_vm, direct_deploy, direct_alice):
    direct_vm.sender = direct_alice
    c = direct_deploy(CONTRACT, "BTC/USD", 50, 1000, 300, 2)
    c.add_source(SRC_A)
    c.add_source(SRC_B)
    return c


def test_config_and_source_validation(feed, direct_vm, direct_bob):
    cfg = feed.get_config()
    assert cfg["sources"] == [SRC_A, SRC_B] and cfg["tolerance_bps"] == 50 and cfg["min_sources"] == 2
    for bad in ["http://x.com/a||b", "https://127.0.0.1/a||b", "https://api.x.com/a", "https://api.x.com/a||"]:
        with direct_vm.expect_revert("source must look like"):
            feed.add_source(bad)
    with direct_vm.expect_revert("duplicate"):
        feed.add_source(SRC_A)
    direct_vm.sender = direct_bob
    with direct_vm.expect_revert("owner only"):
        feed.add_source(SRC_C)
    with direct_vm.expect_revert("owner only"):
        feed.clear_sources()


def test_deploy_param_validation(direct_vm, direct_deploy, direct_alice):
    direct_vm.sender = direct_alice
    with direct_vm.expect_revert("symbol must match"):
        direct_deploy(CONTRACT, "btc usd", 50, 1000, 300, 2)


def test_first_update_uses_median_and_stores_history(feed, direct_vm):
    mock_prices(direct_vm, "100000.50", 100100.5)
    out = feed.update()
    assert out["status"] == "accepted"
    latest = feed.get_latest()
    assert latest["price_e6"] == 100050_500000  # 两个数据源的中位数 (均值)
    assert latest["round"] == 1 and latest["updated_at"] > 0
    assert feed.get_round(1)["n"] == 2 and feed.get_round(2) == {}


def test_three_sources_median_ignores_outlier(feed, direct_vm):
    feed.add_source(SRC_C)
    mock_prices(direct_vm, "100000", "100100", "100050")
    feed.update()
    assert feed.get_latest()["price_e6"] == 100050_000000


def test_failed_sources_below_min_sources_reverts(feed, direct_vm):
    direct_vm.clear_mocks()
    direct_vm.mock_web(r".*alpha-prices.*", {"status": 200, "body": json.dumps({"data": {"amount": "100"}})})
    direct_vm.mock_web(r".*beta-prices.*", {"status": 500, "body": "oops"})
    with direct_vm.expect_revert("unavailable or disagree"):
        feed.update()
    assert feed.get_latest()["round"] == 0


def test_garbage_values_are_dropped(feed, direct_vm):
    mock_prices(direct_vm, "NaN", "-5")
    with direct_vm.expect_revert("unavailable or disagree"):
        feed.update()


def test_sources_disagreeing_too_much_reverts(feed, direct_vm):
    mock_prices(direct_vm, "100000", "110000")  # 离散度约 4.8% > 3%
    with direct_vm.expect_revert("disagree too much"):
        feed.update()


def test_jump_needs_confirmation(feed, direct_vm):
    mock_prices(direct_vm, "100000", "100000")
    feed.update()
    mock_prices(direct_vm, "130000", "130000")  # +30% > 10%
    out = feed.update()
    assert out["status"] == "pending_confirmation"
    assert feed.get_latest()["price_e6"] == 100000_000000 and feed.get_latest()["pending_e6"] == 130000_000000
    out = feed.update()  # 第二次独立共识仍是 130000 -> 确认
    assert out["status"] == "confirmed_jump" and feed.get_latest()["price_e6"] == 130000_000000
    assert feed.get_latest()["pending_e6"] == 0 and feed.get_latest()["round"] == 2


def test_pending_discarded_if_price_returns(feed, direct_vm):
    mock_prices(direct_vm, "100000", "100000")
    feed.update()
    mock_prices(direct_vm, "130000", "130000")
    feed.update()  # pending
    mock_prices(direct_vm, "100500", "100500")  # 回到正常区间 -> 正常接受并清除 pending
    out = feed.update()
    assert out["status"] == "accepted" and feed.get_latest()["pending_e6"] == 0


def test_validator_tolerance(feed, direct_vm):
    mock_prices(direct_vm, "100000", "100000")
    feed.update()
    # validator 看到偏差 0.3% (<=0.5%) 通过
    mock_prices(direct_vm, "100300", "100300")
    assert direct_vm.run_validator() is True
    # 偏差 1% (>0.5%) 拒绝
    mock_prices(direct_vm, "101000", "101000")
    assert direct_vm.run_validator() is False
    # validator 自己抓不到数据 -> 与 leader 不一致 -> 拒绝
    direct_vm.clear_mocks()
    direct_vm.mock_web(r".*", {"status": 503, "body": ""})
    assert direct_vm.run_validator() is False


def test_validator_rejects_malformed_leader_results(feed, direct_vm):
    mock_prices(direct_vm, "100000", "100000")
    feed.update()
    assert direct_vm.run_validator(leader_result={"ok": True}) is False
    assert direct_vm.run_validator(leader_result={"ok": True, "price_e6": 1, "n": 1, "spread_bps": 0}) is False  # n < min_sources
    assert direct_vm.run_validator(leader_error=Exception("boom")) is False


def test_clear_sources(feed, direct_vm):
    feed.clear_sources()
    assert feed.get_config()["sources"] == []
    with direct_vm.expect_revert("not enough sources"):
        feed.update()


def test_pure_helpers(direct_vm, direct_deploy):
    direct_deploy(CONTRACT, "ETH/USD", 50, 1000, 300, 2)
    import sys

    m = sys.modules["_contract_banded_price_feed"]
    assert m._extract({"a": [{"b": "1.5"}]}, "a.0.b") == "1.5"
    assert m._extract({"a": 1}, "a.b") is None and m._extract({"a": []}, "a.3") is None
    assert m._to_e6("1.234567891") == 1_234567 and m._to_e6("0") is None and m._to_e6("abc") is None
    assert m._median([3, 1, 2]) == 2 and m._median([1, 2, 3, 10]) == 2
    assert m._bps_diff(100, 101) == 100 and m._bps_diff(0, 1) == 10**9


def test_real_world_payload_shapes(direct_vm, direct_deploy, direct_alice):
    """用 2026-12-03 实际抓到的 Coinbase / Kraken / CoinGecko 返回结构验证取值路径."""
    direct_vm.sender = direct_alice
    c = direct_deploy(CONTRACT, "BTC/USD", 50, 1000, 300, 2)
    coinbase = "https://api.coinbase.com/v2/prices/BTC-USD/spot||data.amount"
    kraken = "https://api.kraken.com/0/public/Ticker?pair=XBTUSD||result.XXBTZUSD.c.0"
    gecko = "https://api.coingecko.com/api/v3/simple/price?ids=bitcoin&vs_currencies=usd||bitcoin.usd"
    for s in (coinbase, kraken, gecko):
        c.add_source(s)
    direct_vm.clear_mocks()
    direct_vm.mock_web(r".*coinbase.*", {"status": 200, "body": '{"data":{"amount":"59479.605","base":"BTC","currency":"USD"}}'})
    direct_vm.mock_web(r".*kraken.*", {"status": 200, "body": '{"error":[],"result":{"XXBTZUSD":{"c":["59486.20000","0.00020570"]}}}'})
    direct_vm.mock_web(r".*coingecko.*", {"status": 200, "body": '{"bitcoin":{"usd":59485}}'})
    c.update()
    assert c.get_latest()["price_e6"] == 59485_000000
