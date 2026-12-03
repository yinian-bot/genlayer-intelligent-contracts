# { "Depends": "py-genlayer:1jb45aa8ynh2a9c9xn3b7qqh8sm5q93hwfp7jqmwsfhh8jpz09h6" }
"""
BandedPriceFeed - 多数据源 + 容差共识 + 跳变二次确认 的价格喂价原语 (不用 LLM, 纯 web 共识).

做法:
  * owner 配置 1~5 个公开 JSON API 数据源, 格式 "https://域名/路径||a.b.c" (|| 后面是 JSON 取值路径)
  * update(): leader 抓取所有数据源 -> 取中位数 (微单位整数, 避免浮点) -> 计算数据源之间的离散度 spread_bps
  * 每个 validator 独立重新抓取并计算, 只有 "数据源数量足够 + 中位数在 tolerance_bps 内 + 都认为离散度合格"
    才通过共识, 这样网页数据的小幅波动不会让共识失败, 但被篡改的数据源会被拒绝
  * 防抖: 新价格相对上次价格跳变超过 max_jump_bps 时, 不立刻生效, 先存为 pending;
    必须再来一次独立共识且仍落在 tolerance 内才确认 (防止单次异常数据/攻击)
  * 保留最近 24 轮历史; 价格单位 1e-6 (price_e6)
注意: 数据源 API 可能有限流/地区限制, 部署前先在 Studio 里手动 update() 验证 source 可用.
"""

import json
import re
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation

from genlayer import *

MAX_SOURCES = 5
HISTORY = 24
SOURCE_RE = re.compile(r"https://[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}/[^\s|\"'<>]*\|\|[A-Za-z0-9_.\[\]-]{1,64}")
SYMBOL_RE = re.compile(r"[A-Z0-9/_-]{1,16}")
E6 = Decimal(1_000_000)


def _extract(data, path: str):
    """按 a.b.0.c 形式从解析后的 JSON 取值; 取不到返回 None."""
    cur = data
    for part in path.replace("[", ".").replace("]", "").split("."):
        if part == "":
            continue
        if isinstance(cur, dict):
            if part not in cur:
                return None
            cur = cur[part]
        elif isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        else:
            return None
    return cur


def _to_e6(value):
    """字符串/数字 -> 微单位整数; 非法或 <=0 返回 None."""
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    if not dec.is_finite() or dec <= 0:
        return None
    return int(dec * E6)


def _median(values: list) -> int:
    ordered = sorted(values)
    mid = len(ordered) // 2
    if len(ordered) % 2:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) // 2


def _bps_diff(a: int, b: int) -> int:
    """|a-b| 相对 a 的基点数 (向上取整); a<=0 时视为无穷大."""
    if a <= 0:
        return 10**9
    return (abs(a - b) * 10_000 + a - 1) // a


def _valid_round(r) -> bool:
    return (
        isinstance(r, dict)
        and set(r) == {"ok", "price_e6", "n", "spread_bps"}
        and isinstance(r["ok"], bool)
        and isinstance(r["price_e6"], int)
        and isinstance(r["n"], int)
        and isinstance(r["spread_bps"], int)
    )


class BandedPriceFeed(gl.Contract):
    owner: Address
    symbol: str
    sources: DynArray[str]
    tolerance_bps: u32  # validator 与 leader 中位数允许偏差
    max_jump_bps: u32  # 超过则需二次确认
    max_spread_bps: u32  # 数据源之间最大离散度
    min_sources: u32
    price_e6: u256
    updated_at: u256
    round_id: u32
    has_pending: bool
    pending_e6: u256
    history: TreeMap[u32, str]  # round % HISTORY -> json

    def __init__(
        self,
        symbol: str,
        tolerance_bps: int,
        max_jump_bps: int,
        max_spread_bps: int,
        min_sources: int,
    ):
        if not SYMBOL_RE.fullmatch(symbol):
            raise gl.vm.UserError("[EXPECTED] symbol must match [A-Z0-9/_-]{1,16}")
        if not (1 <= tolerance_bps <= 1000 and 1 <= max_jump_bps <= 5000 and 1 <= max_spread_bps <= 2000):
            raise gl.vm.UserError("[EXPECTED] bps parameter out of range")
        if not (1 <= min_sources <= MAX_SOURCES):
            raise gl.vm.UserError("[EXPECTED] min_sources must be 1..5")
        self.owner = gl.message.sender_address
        self.symbol = symbol
        self.tolerance_bps = u32(tolerance_bps)
        self.max_jump_bps = u32(max_jump_bps)
        self.max_spread_bps = u32(max_spread_bps)
        self.min_sources = u32(min_sources)
        self.price_e6 = u256(0)
        self.updated_at = u256(0)
        self.round_id = u32(0)
        self.has_pending = False
        self.pending_e6 = u256(0)

    # ------------------------------------------------------------------ owner
    def _only_owner(self) -> None:
        if gl.message.sender_address != self.owner:
            raise gl.vm.UserError("[EXPECTED] owner only")

    @gl.public.write
    def add_source(self, source: str) -> None:
        self._only_owner()
        if not isinstance(source, str) or not SOURCE_RE.fullmatch(source):
            raise gl.vm.UserError('[EXPECTED] source must look like "https://host/path||json.path"')
        if len(self.sources) >= MAX_SOURCES:
            raise gl.vm.UserError("[EXPECTED] too many sources")
        for s in self.sources:
            if s == source:
                raise gl.vm.UserError("[EXPECTED] duplicate source")
        self.sources.append(source)

    @gl.public.write
    def clear_sources(self) -> None:
        self._only_owner()
        while len(self.sources) > 0:
            self.sources.pop()
        self.has_pending = False

    # ------------------------------------------------------------------ update
    @gl.public.write
    def update(self) -> dict:
        if len(self.sources) < int(self.min_sources):
            raise gl.vm.UserError("[EXPECTED] not enough sources configured")
        sources = [s for s in self.sources]
        min_sources = int(self.min_sources)
        max_spread = int(self.max_spread_bps)
        tolerance = int(self.tolerance_bps)

        def leader_fn() -> dict:
            prices = []
            for src in sources:
                url, path = src.split("||", 1)
                try:
                    res = gl.nondet.web.get(url)
                    if res.status != 200:
                        continue
                    value = _extract(json.loads(res.body.decode("utf-8")), path)
                except Exception:
                    continue
                p = _to_e6(value)
                if p is not None:
                    prices.append(p)
            if len(prices) < min_sources:
                return {"ok": False, "price_e6": 0, "n": len(prices), "spread_bps": 0}
            med = _median(prices)
            spread = max(_bps_diff(med, max(prices)), _bps_diff(med, min(prices)))
            return {"ok": spread <= max_spread, "price_e6": med, "n": len(prices), "spread_bps": spread}

        def validator_fn(leaders_res: gl.vm.Result) -> bool:
            if not isinstance(leaders_res, gl.vm.Return) or not _valid_round(leaders_res.calldata):
                return False
            lead = leaders_res.calldata
            mine = leader_fn()
            if lead["ok"] != mine["ok"]:
                return False
            if not lead["ok"]:
                return True  # 双方都认为数据不可用/离散度过大, 一致拒绝
            if lead["n"] < min_sources:
                return False
            return _bps_diff(lead["price_e6"], mine["price_e6"]) <= tolerance

        result = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        if not _valid_round(result):
            raise gl.vm.UserError("[LLM_ERROR] invalid consensus round")
        if not result["ok"]:
            raise gl.vm.UserError("[EXPECTED] sources unavailable or disagree too much; nothing stored")

        new_price = int(result["price_e6"])
        status = "accepted"
        old = int(self.price_e6)
        if old > 0 and _bps_diff(old, new_price) > int(self.max_jump_bps):
            confirmed = self.has_pending and _bps_diff(int(self.pending_e6), new_price) <= int(self.tolerance_bps) * 2
            if not confirmed:
                self.has_pending = True
                self.pending_e6 = u256(new_price)
                return {"status": "pending_confirmation", "price_e6": old, "candidate_e6": new_price}
            status = "confirmed_jump"
        self.has_pending = False
        self.pending_e6 = u256(0)

        now = int(datetime.now(timezone.utc).timestamp())
        self.price_e6 = u256(new_price)
        self.updated_at = u256(now)
        self.round_id = u32(int(self.round_id) + 1)
        self.history[u32(int(self.round_id) % HISTORY)] = json.dumps(
            {"round": int(self.round_id), "price_e6": new_price, "n": result["n"], "spread_bps": result["spread_bps"], "ts": now}
        )
        return {"status": status, "price_e6": new_price, "round": int(self.round_id)}

    # ------------------------------------------------------------------ views
    @gl.public.view
    def get_latest(self) -> dict:
        return {
            "symbol": self.symbol,
            "price_e6": int(self.price_e6),
            "updated_at": int(self.updated_at),
            "round": int(self.round_id),
            "pending_e6": int(self.pending_e6) if self.has_pending else 0,
        }

    @gl.public.view
    def get_config(self) -> dict:
        return {
            "owner": self.owner.as_hex,
            "sources": [s for s in self.sources],
            "tolerance_bps": int(self.tolerance_bps),
            "max_jump_bps": int(self.max_jump_bps),
            "max_spread_bps": int(self.max_spread_bps),
            "min_sources": int(self.min_sources),
        }

    @gl.public.view
    def get_round(self, round_id: int) -> dict:
        raw = self.history.get(u32(round_id % HISTORY), "")
        data = json.loads(raw) if raw else {}
        return data if data.get("round") == round_id else {}
