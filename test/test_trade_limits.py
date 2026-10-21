"""限制帳（ADR-0013）的單元測試：有效區間、衝突、只增不改、讓步。"""

import pytest

from utils.rules.trade_limits import (
    RULE_CASH_MAX,
    RULE_STOCK_COUNT_MIN,
    TIER_COST_NOISE,
    TIER_OFFICIAL,
    TIER_RISK_DISCIPLINE,
    active_limits,
    append_limits,
    effective_bounds,
    make_limit,
    make_relaxation,
)


def _ledger(*limits: dict) -> list:
    return append_limits([], list(limits))


# TLIM-01：上限取最小、下限取最大
def test_effective_bounds_take_tightest_upper_and_lower():
    ledger = _ledger(
        make_limit("2317", "single_stock_limit", "open", TIER_OFFICIAL, "單股上限", max_weight=0.10),
        make_limit("2317", "hold_no_add", "strategist", TIER_COST_NOISE, "HOLD", max_weight=0.06),
        make_limit("2317", "shift_cap", "open", TIER_COST_NOISE, "單日變動", max_weight=0.11, min_weight=0.01),
    )
    bounds = effective_bounds(ledger, "2317")
    assert (bounds.lower, bounds.upper) == (0.01, 0.06)
    assert bounds.upper_limit["kind"] == "hold_no_add"


# TLIM-02：上限 < 下限時等級高的贏；同級上限贏
@pytest.mark.parametrize(
    "upper_tier, lower_tier, expected",
    [(TIER_RISK_DISCIPLINE, TIER_COST_NOISE, 0.02), (TIER_COST_NOISE, TIER_RISK_DISCIPLINE, 0.05), (TIER_COST_NOISE, TIER_COST_NOISE, 0.02)],
)
def test_conflict_resolved_by_tier(upper_tier, lower_tier, expected):
    ledger = _ledger(
        make_limit("2303", "upper", "a", upper_tier, "上限", max_weight=0.02),
        make_limit("2303", "lower", "b", lower_tier, "下限", min_weight=0.05),
    )
    bounds = effective_bounds(ledger, "2303")
    assert bounds.lower == bounds.upper == expected


# TLIM-03：同內容的筆不重複記，id＝位置，舊筆不被改動
def test_append_limits_dedups_and_never_mutates_existing():
    first = make_limit("2330", "single_stock_limit", "open", TIER_OFFICIAL, "上限", max_weight=0.25)
    ledger = _ledger(first)
    snapshot = [dict(limit) for limit in ledger]
    merged = append_limits(ledger, [dict(first), make_limit("2330", "hold_no_add", "strategist", TIER_COST_NOISE, "HOLD", max_weight=0.2)])
    assert [limit["id"] for limit in merged] == [0, 1]
    assert merged[0] == snapshot[0]
    assert ledger == snapshot


# TLIM-04：讓步新增一筆 relax，被讓的筆從有效限制中消失；不可讓的筆拋錯
def test_relaxation_removes_only_relaxable_limit():
    ledger = _ledger(
        make_limit("1101", "hold_no_add", "strategist", TIER_COST_NOISE, "HOLD", max_weight=0.03,
                   relaxable_for=(RULE_CASH_MAX, RULE_STOCK_COUNT_MIN)),
        make_limit("1101", "sell_signal", "strategist", TIER_RISK_DISCIPLINE, "停損", max_weight=0.01),
    )
    hold_limit, sell_limit = ledger
    ledger = append_limits(ledger, [make_relaxation(hold_limit, RULE_CASH_MAX, "allocator", "現金超標")])
    assert [limit["kind"] for limit in active_limits(ledger, "1101")] == ["sell_signal"]
    with pytest.raises(ValueError):
        make_relaxation(sell_limit, RULE_CASH_MAX, "allocator", "現金超標")


# TLIM-05：沒有上限的股票最多 100%，沒有下限的是 0
def test_bounds_default_when_no_limits():
    bounds = effective_bounds([], "9999")
    assert (bounds.lower, bounds.upper) == (0.0, 1.0)


# TLIM-06：main.py 逐節點累積 state 時，帳本要附加而不是被最後一個節點蓋掉
def test_apply_node_update_appends_ledger_and_overwrites_other_fields():
    from utils.runtime.state_manager import apply_node_update

    opening = make_limit("2330", "single_stock_limit", "opening", TIER_OFFICIAL, "上限", max_weight=0.25)
    strategist = make_limit("2330", "hold_no_add", "strategist", TIER_COST_NOISE, "HOLD", max_weight=0.2)
    state = apply_node_update({"trade_limits": [], "selected_stocks": ["A"]}, {"trade_limits": [opening]})
    state = apply_node_update(state, {"trade_limits": [strategist], "selected_stocks": ["B"]})

    assert [limit["by"] for limit in state["trade_limits"]] == ["opening", "strategist"]
    assert state["selected_stocks"] == ["B"]
