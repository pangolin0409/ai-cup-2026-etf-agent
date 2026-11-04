"""
各組件寫進限制帳的筆（ADR-0013 寫入點 ①②③）：開工、Selector、Strategist 各一個函數。

不做什麼：不讀寫 state，不求解；呼叫端給事實，這裡只決定「寫哪幾筆、幾級、可為誰讓」。
上游：orchestrator 的開工節點、SelectorAgent、StrategistAgent。
下游：append_limits 併進 PipelineState.trade_limits，Allocator 求解時讀。
不變量：每筆的 by 等於呼叫它的組件（不變量 L2）。
"""

from config import settings
from utils.rules.single_stock_overage import calculate_actual_weight, limit_for
from utils.rules.trade_limits import (
    RULE_CASH_MAX,
    RULE_STOCK_COUNT_MIN,
    TIER_COST_NOISE,
    TIER_OFFICIAL,
    TIER_RISK_DISCIPLINE,
    make_limit,
)

BY_OPENING, BY_SELECTOR, BY_STRATEGIST = "opening", "selector", "strategist"

SINGLE_STOCK_LIMIT = "single_stock_limit"
SHIFT_CAP = "shift_cap"
REENTRY_COOLDOWN = "reentry_cooldown"
RISK_OFF_SEMICONDUCTOR = "risk_off_semiconductor"
SELECTOR_EXCLUSION = "selector_exclusion"
BENCH = "bench"
TELECOM_FLOOR = "telecom_floor"
SELL_SIGNAL = "sell_signal"
HOLD_NO_ADD = "hold_no_add"
HALF_HOLD_NO_ADD = "half_hold_no_add"
BUY_LOCK = "buy_lock"

def current_weights_of(current_holdings: dict, market_data: dict, account_value: float) -> dict[str, float]:
    """{code: 目前持股權重}，用前一日收盤價計；三個寫入點共用同一個基準。"""

    return {
        code: calculate_actual_weight(code, current_holdings, market_data, account_value)
        for code in current_holdings
    }


def buy_cap_of(code: str, current_weight: float) -> float:
    """單股上限那一筆的 max_weight：加碼只到上限 × BUY_CAP_RATIO；已在這條與上限之間的維持原權重，超過上限才砍回上限。"""

    limit = limit_for(code)
    return min(limit, max(limit * settings.BUY_CAP_RATIO, current_weight))


# HOLD、候補只是成本與雜訊考量，現金或檔數守不住時可以先讓（ADR-0013 讓步順序）
COST_NOISE_RELAXABLE_FOR = (RULE_CASH_MAX, RULE_STOCK_COUNT_MIN)


def opening_limits(
    universe_codes: list[str],
    current_weights: dict[str, float],
    cooldown_codes: set[str],
    risk_off_semiconductor_codes: set[str],
) -> list[dict]:
    """① 開工：單股上限、單日變動上限、冷卻期、半導體防禦不加碼。

    Args:
        universe_codes: 今天可能被配置的股票（候選池＋持股＋電信白名單）。
        current_weights: {code: 目前持股權重}，沒持股為 0。
        cooldown_codes: 全賣後還在冷卻期、目前沒持股的股票。
        risk_off_semiconductor_codes: 半導體防禦開啟時的半導體股；沒開就是空集合。
    """

    limits = []
    shift = settings.MAX_DAILY_ALLOCATION_SHIFT_PCT
    for code in universe_codes:
        weight = current_weights.get(code, 0.0)
        limits.append(make_limit(code, SINGLE_STOCK_LIMIT, BY_OPENING, TIER_OFFICIAL,
                                 f"單股上限 {limit_for(code):.0%}，加碼最多到 {limit_for(code) * settings.BUY_CAP_RATIO:.1%}",
                                 max_weight=buy_cap_of(code, weight)))
        limits.append(make_limit(code, SHIFT_CAP, BY_OPENING, TIER_COST_NOISE,
                                 f"單日配置變動不超過 {shift:.0%}",
                                 max_weight=weight + shift, min_weight=max(weight - shift, 0.0)))
    for code in sorted(cooldown_codes):
        limits.append(make_limit(code, REENTRY_COOLDOWN, BY_OPENING, TIER_RISK_DISCIPLINE,
                                 f"全賣後 {settings.REENTRY_COOLDOWN_TRADING_DAYS} 個交易日內不買回", max_weight=0.0))
    for code in sorted(risk_off_semiconductor_codes):
        limits.append(make_limit(code, RISK_OFF_SEMICONDUCTOR, BY_OPENING, TIER_RISK_DISCIPLINE,
                                 "半導體防禦期間不加碼", max_weight=current_weights.get(code, 0.0)))
    return limits


def selector_limits(
    excluded_codes: list[str],
    unheld_bench_codes: list[str],
    telecom_floor_codes: list[str],
    current_weights: dict[str, float],
) -> list[dict]:
    """② Selector：安全閥排除不加碼、候補先不配、半導體防禦換進的電信保底。"""

    limits = [
        make_limit(code, SELECTOR_EXCLUSION, BY_SELECTOR, TIER_RISK_DISCIPLINE,
                   "今日安全閥排除（超買或連續重挫），不加碼", max_weight=current_weights.get(code, 0.0))
        for code in excluded_codes
    ]
    limits += [
        make_limit(code, BENCH, BY_SELECTOR, TIER_COST_NOISE, "候補，檔數或現金守不住時才配置",
                   max_weight=0.0, relaxable_for=COST_NOISE_RELAXABLE_FOR)
        for code in unheld_bench_codes
    ]
    if telecom_floor_codes:
        floor_each = settings.TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT / len(telecom_floor_codes)
        limits += [
            make_limit(code, TELECOM_FLOOR, BY_SELECTOR, TIER_RISK_DISCIPLINE,
                       "半導體防禦：電信保底配置", min_weight=floor_each)
            for code in telecom_floor_codes
        ]
    return limits


def _signal_limit(code: str, signal: dict, weight: float) -> dict | None:
    action = signal.get("action")
    if action == "SELL":
        sell_amount = signal.get("position_action", {}).get("sell_amount", 0.0)
        return make_limit(code, SELL_SIGNAL, BY_STRATEGIST, TIER_RISK_DISCIPLINE,
                          f"賣出信號：賣掉持股的 {sell_amount:.0%}", max_weight=weight * (1 - sell_amount))
    if action == "HOLD":
        return make_limit(code, HOLD_NO_ADD, BY_STRATEGIST, TIER_COST_NOISE, "觀望，不加碼",
                          max_weight=weight, relaxable_for=COST_NOISE_RELAXABLE_FOR)
    if action == "BUY" and settings.ALLOCATOR_BUY_LOCK_ENABLED and weight > 0:
        return make_limit(code, BUY_LOCK, BY_STRATEGIST, TIER_COST_NOISE, "買進信號的持股不減碼",
                          min_weight=min(weight, limit_for(code)))
    return None


def strategist_limits(
    signal_analysis: dict, current_weights: dict[str, float], half_hold_codes: set[str]
) -> list[dict]:
    """③ Strategist：SELL 上限、HOLD 上限、BUY 下限（BUY 鎖開啟時），以及 Half_Hold 不加碼。

    Args:
        half_hold_codes: 已減碼過（Half_Hold）且政策禁止加碼的持股。
    """

    limits = []
    for code, signal in signal_analysis.items():
        weight = current_weights.get(code, 0.0)
        limit = _signal_limit(code, signal, weight)
        if limit:
            limits.append(limit)
        if code in half_hold_codes:
            limits.append(make_limit(code, HALF_HOLD_NO_ADD, BY_STRATEGIST, TIER_RISK_DISCIPLINE,
                                     "已減碼過（Half_Hold），不加碼", max_weight=weight,
                                     relaxable_for=(RULE_CASH_MAX,)))
    return limits
