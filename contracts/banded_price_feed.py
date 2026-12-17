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
  * 决定绑定: leader 的结果里带上 "decision" (publish / pending / confirm / reject), 由价格和当前链上状态
    (上次价格、是否有 pending、pending 价格、max_jump_bps、tolerance_bps) 确定性算出;
    validator 用同一份当前状态独立算出自己的中位数和自己的决定, 并且用 leader 的价格重算决定,
    只有 "价格在容差内 + leader 声称的决定 == 由 leader 价格重算的决定 == validator 自己的决定" 才通过。
    这样容差内但落在跳变阈值两侧的两个价格 (例如上次 100、阈值 10%、validator 110 时的 109.9 与 110.1)
    不会被当成一致。写入存储时的决定同样由已达成共识的 leader 价格重算, 不信任 leader 给的字段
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


DECISIONS = ("publish", "pending", "confirm", "reject")


def _decide(price: int, prev: int, max_jump_bps: int, has_pending: bool, pending: int, tolerance_bps: int) -> str:
    """由价格 + 当前状态确定性地算出本轮决定 (纯函数, leader / validator / 写入存储共用):
    publish = 直接发布; pending = 跳变过大, 存为待确认; confirm = 跳变被上一轮 pending 确认后发布."""
    if prev > 0 and _bps_diff(prev, price) > max_jump_bps:
        if has_pending and _bps_diff(pending, price) <= tolerance_bps * 2:
            return "confirm"
        return "pending"
    return "publish"


def _valid_round(r) -> bool:
    return (
        isinstance(r, dict)
        and set(r) == {"ok", "price_e6", "n", "spread_bps", "decision"}
        and isinstance(r["ok"], bool)
        and isinstance(r["decision"], str)
        and r["decision"] in DECISIONS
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
        # 共识开始前的状态快照: leader、validator、写入存储都用同一份, 决定只由它和价格决定
        prev_price = int(self.price_e6)
        max_jump = int(self.max_jump_bps)
        had_pending = bool(self.has_pending)
        prev_pending = int(self.pending_e6)

        def decide(price: int, ok: bool) -> str:
            if not ok:
                return "reject"
            return _decide(price, prev_price, max_jump, had_pending, prev_pending, tolerance)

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
                return {"ok": False, "price_e6": 0, "n": len(prices), "spread_bps": 0, "decision": "reject"}
            med = _median(prices)
            spread = max(_bps_diff(med, max(prices)), _bps_diff(med, min(prices)))
            ok = spread <= max_spread
            return {"ok": ok, "price_e6": med, "n": len(prices), "spread_bps": spread, "decision": decide(med, ok)}

        def validator_fn(leaders_res: gl.vm.Result) -> bool:
            if not isinstance(leaders_res, gl.vm.Return) or not _valid_round(leaders_res.calldata):
                return False
            lead = leaders_res.calldata
            mine = leader_fn()
            if lead["ok"] != mine["ok"]:
                return False
            # 1) leader 声称的决定必须等于用 leader 价格 + 当前状态重算出来的决定 (不能乱报)
            if lead["decision"] != decide(int(lead["price_e6"]), bool(lead["ok"])):
                return False
            # 2) validator 用自己的中位数 + 同一份当前状态独立算出的决定, 必须和 leader 的决定完全相同
            if mine["decision"] != lead["decision"]:
                return False
            if not lead["ok"]:
                return True  # 双方都认为数据不可用/离散度过大, 一致拒绝
            if lead["n"] < min_sources:
                return False
            # 3) 价格仍须在容差内
            return _bps_diff(lead["price_e6"], mine["price_e6"]) <= tolerance

        result = gl.vm.run_nondet_unsafe(leader_fn, validator_fn)
        if not _valid_round(result):
            raise gl.vm.UserError("[LLM_ERROR] invalid consensus round")
        if not result["ok"]:
            raise gl.vm.UserError("[EXPECTED] sources unavailable or disagree too much; nothing stored")

        new_price = int(result["price_e6"])
        status = "accepted"
        old = prev_price
        # 写入存储的决定由已达成共识的 leader 价格 + 状态快照重算, 不直接采用 result["decision"]
        decision = decide(new_price, True)
        if decision != result["decision"]:
            raise gl.vm.UserError("[EXPECTED] leader decision does not match the agreed price; nothing stored")
        if decision == "pending":
            self.has_pending = True
            self.pending_e6 = u256(new_price)
            return {"status": "pending_confirmation", "price_e6": old, "candidate_e6": new_price}
        if decision == "confirm":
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
