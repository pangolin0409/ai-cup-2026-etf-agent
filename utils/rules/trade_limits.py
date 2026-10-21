"""
當天限制帳（ADR-0013）：各組件寫下「這檔最多／最少配多少、幾級、可為誰讓」，Allocator 在區間內求解。

不做什麼：不決定配置；只存限制、算有效區間、記讓步。
上游：開工節點、Selector、Strategist、Allocator 各自新增自己的筆（寫法見 trade_limit_writers.py）。
下游：Allocator 求解；PipelineState 用 append_limits 當 reducer，daily_log 存每個節點新增的筆。
不變量：只增不改——舊筆不修改、不刪除；讓步也是新增一筆 relax，指向被讓的那筆。
"""

from dataclasses import dataclass

TIER_SURVIVAL = 0  # Active Share 連 2 天、累積 3 次警告
TIER_OFFICIAL = 1  # 現金 <25%、20–30 檔、單股上限、150 檔
TIER_RISK_DISCIPLINE = 2  # 硬停損、安全閥、risk-off、Half_Hold、冷卻期
TIER_COST_NOISE = 3  # HOLD 不加碼、單日變動上限

RULE_CASH_MAX = "cash_max"
RULE_STOCK_COUNT_MIN = "stock_count_min"

RELAX_KIND = "relax"
NO_UPPER_LIMIT = 1.0  # 沒有上限的股票最多配到 100%


@dataclass(frozen=True)
class LimitBounds:
    """一檔股票的有效區間，附上決定上下限的那筆（衝突時給 D-Plan 說明用）。"""

    lower: float
    upper: float
    upper_limit: dict | None
    lower_limit: dict | None


def make_limit(
    code: str,
    kind: str,
    by: str,
    tier: int,
    reason: str,
    max_weight: float | None = None,
    min_weight: float | None = None,
    relaxable_for: tuple[str, ...] = (),
) -> dict:
    """新增一筆限制。max_weight／min_weight 至少給一個；relaxable_for 空＝絕不讓步。"""

    if max_weight is None and min_weight is None:
        raise ValueError(f"{code} {kind}：限制至少要有上限或下限")
    return {
        "code": code,
        "kind": kind,
        "by": by,
        "tier": tier,
        "reason": reason,
        "max_weight": max_weight,
        "min_weight": min_weight,
        "relaxable_for": list(relaxable_for),
    }


def make_relaxation(limit: dict, rule: str, by: str, reason: str) -> dict:
    """為了守 rule 讓掉 limit；limit 沒寫可為 rule 讓步就拋錯（不變量 L4）。"""

    if rule not in limit["relaxable_for"]:
        raise ValueError(f"{limit['code']} {limit['kind']} 不可為 {rule} 讓步")
    return {
        "code": limit["code"],
        "kind": RELAX_KIND,
        "by": by,
        "tier": limit["tier"],
        "reason": reason,
        "max_weight": None,
        "min_weight": None,
        "relaxable_for": [],
        "relaxes": limit["id"],
        "for_rule": rule,
    }


def _content_key(limit: dict) -> tuple:
    return tuple(sorted((key, repr(value)) for key, value in limit.items() if key != "id"))


def append_limits(existing: list | None, new: list | None) -> list:
    """帳本的 reducer：依序附加新筆，id＝在帳本的位置；內容完全相同的筆不重複記。

    同一天重跑節點（Layer 2 重選股、Allocator 重試）會寫出相同的筆，去重才不會越記越多。
    """

    ledger = list(existing or [])
    seen = {_content_key(limit) for limit in ledger}
    for limit in new or []:
        key = _content_key(limit)
        if key in seen:
            continue
        seen.add(key)
        ledger.append({**limit, "id": len(ledger)})
    return ledger


def relaxed_ids(ledger: list) -> set[int]:
    return {limit["relaxes"] for limit in ledger if limit["kind"] == RELAX_KIND}


def active_limits(ledger: list, code: str) -> list[dict]:
    """這檔還有效的限制：排除 relax 筆本身，以及已被讓掉的筆。"""

    relaxed = relaxed_ids(ledger)
    return [
        limit for limit in ledger
        if limit["code"] == code and limit["kind"] != RELAX_KIND and limit["id"] not in relaxed
    ]


def limited_codes(ledger: list) -> set[str]:
    """帳本上有記錄的股票；Allocator 只碰這些。"""

    return {limit["code"] for limit in ledger}


def effective_bounds(ledger: list, code: str) -> LimitBounds:
    """有效上限取最小、下限取最大；上限 < 下限時等級高（數字小）的贏，同級上限贏（不買比較保守）。"""

    limits = active_limits(ledger, code)
    upper_limits = [limit for limit in limits if limit["max_weight"] is not None]
    lower_limits = [limit for limit in limits if limit["min_weight"] is not None]
    upper_limit = min(upper_limits, key=lambda limit: (limit["max_weight"], limit["tier"]), default=None)
    lower_limit = max(lower_limits, key=lambda limit: (limit["min_weight"], -limit["tier"]), default=None)
    upper = upper_limit["max_weight"] if upper_limit else NO_UPPER_LIMIT
    lower = lower_limit["min_weight"] if lower_limit else 0.0

    if upper < lower:
        if upper_limit["tier"] <= lower_limit["tier"]:
            lower = upper
        else:
            upper = lower
    return LimitBounds(lower=lower, upper=upper, upper_limit=upper_limit, lower_limit=lower_limit)


def binding_limit(bounds: LimitBounds, allocation: float, tolerance: float = 1e-9) -> dict | None:
    """配置貼著哪一筆限制：先看上限，再看大於 0 的下限；都沒貼著回 None。"""

    if bounds.upper_limit and abs(allocation - bounds.upper) <= tolerance:
        return bounds.upper_limit
    if bounds.lower_limit and bounds.lower > 0 and abs(allocation - bounds.lower) <= tolerance:
        return bounds.lower_limit
    return None
