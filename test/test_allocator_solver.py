"""限制帳求解（ADR-0013）：比例分錢的手算驗證、讓步順序，以及不變量 L1、L3、L4、L5。"""

import random

import pytest

from conftest import make_indicators, with_trade_limits

from config import settings
from agents.allocator import AllocatorAgent
from agents.allocator.solver import fill_within_bounds
from agents.compliance_checker import check_cash_ratio, check_single_stock_limit, check_stock_count
from utils.rules import trade_limit_writers as writers
from utils.rules.trade_limits import LimitBounds, append_limits
from utils.settle.portfolio_writer import compute_next_holdings

ACCOUNT_VALUE = 1_000_000_000.0
PRICE = 10.0  # 低股價：每張 1 萬，整股捨入對比例的影響小於 0.01%


def _bounds(lower: float, upper: float) -> LimitBounds:
    return LimitBounds(lower=lower, upper=upper, upper_limit=None, lower_limit=None)


# SOL-01：手算——偏好 2:1:1、目標 80% → λ = 0.2 → 40%、20%、20%；A 上限 30% → 剩下 50% 由 B、C 均分
def test_fill_within_bounds_matches_hand_calculation():
    preference = {"A": 2.0, "B": 1.0, "C": 1.0}
    unbounded = fill_within_bounds(preference, {code: _bounds(0.0, 0.5) for code in preference}, 0.8)
    assert unbounded == pytest.approx({"A": 0.4, "B": 0.2, "C": 0.2})

    capped = fill_within_bounds(preference, {"A": _bounds(0.0, 0.3), "B": _bounds(0.0, 0.5), "C": _bounds(0.0, 0.5)}, 0.8)
    assert capped == pytest.approx({"A": 0.3, "B": 0.25, "C": 0.25})


# SOL-02：上限全部頂滿還不到目標就停在上限；偏好 0 的只拿下限
def test_fill_within_bounds_saturates_and_respects_zero_preference():
    preference = {"A": 1.0, "B": 0.0}
    result = fill_within_bounds(preference, {"A": _bounds(0.0, 0.1), "B": _bounds(0.03, 0.1)}, 0.8)
    assert result == pytest.approx({"A": 0.1, "B": 0.03})


def _signal(action: str, confidence: float = 0.7, sell_amount: float = 0.0) -> dict:
    return {"action": action, "confidence": confidence, "position_action": {"sell_amount": sell_amount}}


def _holding(weight: float, tag: str = "Full") -> dict:
    shares = int(weight * ACCOUNT_VALUE / PRICE) // settings.SHARES_PER_LOT * settings.SHARES_PER_LOT
    return {"shares": shares, "avg_cost": PRICE, "holding_days": 5, "position_tag": tag}


def _state(signals: dict, holdings: dict, **extra) -> dict:
    codes = sorted(set(signals) | set(holdings) | set(extra.get("bench_stocks", [])))
    invested = sum(h["shares"] * PRICE for h in holdings.values())
    state = {
        "signal_analysis": signals,
        "current_holdings": holdings,
        "market_data": {code: make_indicators(close=PRICE, ma20=PRICE, ma60=PRICE, k=50, d=50) for code in codes},
        "account_value": ACCOUNT_VALUE,
        "current_cash": ACCOUNT_VALUE - invested,
        "stock_details": {},
        "candidate_pool": [{"code": code, "sector": "測試"} for code in codes],
        "selected_stocks": [code for code in signals if code not in extra.get("bench_stocks", [])],
        "semiconductor_risk_off": {"active": False},
        **extra,
    }
    return with_trade_limits(state)


def _run(state: dict) -> dict:
    scores = {code: 50.0 for code in state["market_data"]}
    return AllocatorAgent(layer2_scores_loader=lambda: scores).run(state)


def _weights(result: dict) -> dict:
    return {code: item["target_shares"] * PRICE / ACCOUNT_VALUE for code, item in result["allocation_plan"].items()}


def _relaxed_codes_in_order(result: dict) -> list[str]:
    return [limit["code"] for limit in result["trade_limits"] if limit["kind"] == "relax"]


# SOL-03（不變量 L1）：★ 補檔數＋補現金同時觸發，Selector 排除的股票仍不加錢
def test_selector_exclusion_never_funded_even_when_count_and_cash_relax():
    signals = {f"B{i}": _signal("BUY") for i in range(3)}
    signals.update({f"H{i}": _signal("HOLD") for i in range(20)})
    signals["HOT"] = _signal("BUY", confidence=0.99)
    state = _state(signals, {"HOT": _holding(0.02)})
    exclusion = writers.selector_limits(["HOT"], [], [], {"HOT": 0.02})
    state["trade_limits"] = append_limits(state["trade_limits"], exclusion)

    result = _run(state)

    assert _relaxed_codes_in_order(result), "這個情境要真的觸發讓步"
    assert _weights(result)["HOT"] <= 0.02 + 1e-9


# SOL-04（不變量 L4）：★ 現金 >25%：先讓候補 BUY，再讓持有中的 HOLD；HOLD 加碼就夠了，Half_Hold 不用讓；SELL 絕不讓
def test_cash_relaxation_follows_order_and_only_touches_relaxable_limits():
    signals = {f"H{i}": _signal("HOLD", confidence=0.6) for i in range(20)}
    signals["HALF"] = _signal("HOLD", confidence=0.9)
    signals["SELL"] = _signal("SELL", sell_amount=0.5)
    signals["BENCH"] = _signal("BUY", confidence=0.5)
    holdings = {code: _holding(0.02) for code in signals if code != "BENCH"}
    holdings["HALF"] = _holding(0.02, tag="Half_Hold")
    state = _state(signals, holdings, bench_stocks=["BENCH"])
    half_hold_limits = writers.strategist_limits({"HALF": signals["HALF"]}, {"HALF": 0.02}, {"HALF"})
    state["trade_limits"] = append_limits(state["trade_limits"], half_hold_limits)

    result = _run(state)

    relaxed = _relaxed_codes_in_order(result)
    assert relaxed[0] == "BENCH"
    assert set(relaxed[1:]) <= {f"H{i}" for i in range(20)} | {"HALF"}
    half_hold_relaxed = [
        limit for limit in result["trade_limits"]
        if limit["kind"] == "relax" and limit["code"] == "HALF" and "Half_Hold" in limit["reason"]
    ]
    assert half_hold_relaxed == []
    assert "SELL" not in relaxed
    assert _weights(result)["SELL"] <= 0.01 + 1e-9
    assert result["allocation_summary"]["cash_ratio"] < settings.CASH_RATIO_MAX


def _random_state(rng: random.Random) -> dict:
    count = rng.randint(22, 34)
    signals, holdings = {}, {}
    for i in range(count):
        code = f"R{i:02d}"
        action = rng.choice(["BUY", "HOLD", "HOLD", "SELL"])
        weight = rng.choice([0.0, 0.0, 0.01, 0.03, 0.06, 0.09])
        if action == "SELL" and weight == 0:
            action = "HOLD"
        signals[code] = _signal(action, confidence=rng.uniform(0.3, 0.95), sell_amount=rng.choice([0.5, 1.0]))
        if weight:
            holdings[code] = _holding(weight)
    return _state(signals, holdings)


# SOL-05（不變量 L3）：★ 隨機持股、信號組合，讓步後可行（沒有守不住的規則），Compliance 對第 1 級一定 PASS
@pytest.mark.parametrize("seed", range(30))
def test_feasible_ledger_always_passes_official_rules(seed):
    result = _run(_random_state(random.Random(seed)))
    if result["adjustment_history"]["unresolved_rules"]:
        pytest.skip("這組隨機情境讓步後仍不可行，不在 L3 範圍")

    plan = result["allocation_plan"]
    assert check_stock_count(plan)["status"] == "PASS"
    assert check_single_stock_limit(plan)["status"] == "PASS"
    assert check_cash_ratio(result["allocation_summary"]["cash_ratio"])["status"] == "PASS"


# SOL-06（不變量 L5）：★ 空手起跑連跑 18 天，HOLD 多、BUY 都頂到單日上限，現金每天都 <25%
def test_cash_stays_below_limit_for_eighteen_days_from_empty():
    rng = random.Random(1027)
    codes = [f"D{i:02d}" for i in range(28)]
    holdings: dict = {}
    for day in range(1, 19):
        signals = {code: _signal("BUY" if rng.random() < 0.2 else "HOLD", confidence=rng.uniform(0.4, 0.9)) for code in codes}
        state = _state(signals, holdings)
        result = _run(state)

        assert result["allocation_summary"]["cash_ratio"] < settings.CASH_RATIO_MAX, f"第 {day} 天現金超標"
        assert check_stock_count(result["allocation_plan"])["status"] == "PASS", f"第 {day} 天檔數不足"
        holdings = compute_next_holdings(holdings, result["allocation_plan"], state["market_data"], "ACCEPT", signals)


# SOL-07：★ Compliance 退件 Active Share → Allocator 寫第 0 級上限（by＝allocator），重疊股權重降到上一輪 × 70%
def test_active_share_feedback_becomes_survival_tier_limit():
    signals = {f"A{i:02d}": _signal("BUY", confidence=0.8) for i in range(22)}
    state = _state(signals, {})
    first = _run(state)
    overlap = ["A00", "A01"]
    state.update({
        "pending_feedback_source": "compliance",
        "allocation_plan": first["allocation_plan"],
        "compliance_check": {"feedback_to_allocator": {"active_share_adjustment": {"overlap_codes": overlap}}},
    })

    second = _run(state)

    limits = [limit for limit in second["trade_limits"] if limit["kind"] == "active_share"]
    assert {limit["code"] for limit in limits} == set(overlap)
    assert {(limit["tier"], limit["by"]) for limit in limits} == {(0, "allocator")}
    for code in overlap:
        cap = first["allocation_plan"][code]["final_allocation"] * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)
        assert second["allocation_plan"][code]["final_allocation"] <= cap + 1e-4


# SOL-08：D-Plan 原因：HOLD 被壓在目前權重記 hold_gate；沒貼著限制的記 redistribution
def test_trace_reason_names_binding_limit():
    signals = {"H": _signal("HOLD")}
    signals.update({f"B{i:02d}": _signal("BUY") for i in range(21)})
    result = _run(_state(signals, {"H": _holding(0.01)}))

    reasons_of = {code: {a["reason"] for a in item["adjustments"]} for code, item in result["allocation_plan"].items()}
    assert "hold_gate" in reasons_of["H"]
    assert "redistribution" in reasons_of["B00"] or "shift_cap" in reasons_of["B00"]
