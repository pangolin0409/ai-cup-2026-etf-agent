"""對應 docs/archive/test_cases/04_risk_checker.txt 的測試案例（RISK-01 ~ RISK-12）。"""

from config import settings
from agents.risk_checker import (
    score_single_stock_concentration,
    score_industry_concentration,
    score_position_structure,
    score_cash_adequacy,
    score_market_adaptation,
    build_suggested_adjustments,
    RiskCheckerAgent,
    ACCEPT,
    REJECT_NEED_ADJUSTMENT,
    STILL_HIGH_BUT_ACCEPT,
)


def _plan(**codes_to_ratio):
    return {code: {"final_allocation": ratio, "target_shares": 1000} for code, ratio in codes_to_ratio.items()}


# RISK-01: 單一股票占比超過20%，扣2分
def test_risk01_single_stock_above_20_percent_scores_two():
    score, warnings = score_single_stock_concentration(_plan(A=0.22))
    assert score == 2.0
    assert warnings


# RISK-02: 單一股票占比超過15%但不到20%，扣1分
def test_risk02_single_stock_between_15_and_20_scores_one():
    score, _ = score_single_stock_concentration(_plan(A=0.17))
    assert score == 1.0


# RISK-03: 單一股票占比剛好等於15%或20%（用「大於」判斷，剛好不加分）
def test_risk03_single_stock_exactly_at_boundaries_no_score():
    score_at_warn, _ = score_single_stock_concentration(_plan(A=settings.SINGLE_STOCK_WARN_RATIO))
    score_at_high, _ = score_single_stock_concentration(_plan(A=settings.SINGLE_STOCK_HIGH_RATIO))
    assert score_at_warn == 0.0
    assert score_at_high == 1.0  # 剛好等於「高」門檻，落在「>警戒線」那一級（1分），不是2分


# RISK-04: 單一產業占比過高會被扣分
def test_risk04_industry_concentration_above_60_scores_two():
    plan = _plan(A=0.35, B=0.30)
    sectors = {"A": "金融", "B": "金融"}
    score, warnings, totals = score_industry_concentration(plan, sectors)
    assert score == 2.0
    assert abs(totals["金融"] - 0.65) < 1e-9


# RISK-05: 持股檔數不在20-30檔範圍內會被扣分
def test_risk05_stock_count_out_of_range_scores_one():
    too_few = _plan(**{f"c{i}": 0.03 for i in range(15)})
    too_many = _plan(**{f"c{i}": 0.02 for i in range(35)})
    score_few, _ = score_position_structure(too_few)
    score_many, _ = score_position_structure(too_many)
    assert score_few == 1.0
    assert score_many == 1.0


# RISK-06: 平均持股比例太小，有手續費風險警告
def test_risk06_tiny_average_holding_scores_half():
    plan = _plan(**{f"c{i}": 0.01 for i in range(20)})  # 平均1%，低於2%門檻
    score, warnings = score_position_structure(plan)
    assert score >= 0.5
    assert any("手續費" in w for w in warnings)


# RISK-07: 現金不足安全水位會被扣分
def test_risk07_cash_below_safety_floor_scores_one():
    score, warnings = score_cash_adequacy(settings.CASH_INSUFFICIENT_RATIO - 0.02)  # 低於安全水位下限
    assert score == 1.0
    assert warnings


# RISK-08: 大盤大跌時，現金不夠會額外扣分
def test_risk08_large_decline_with_low_cash_scores_one():
    score, warnings = score_market_adaptation(0.18, {"is_large_decline": True, "volatility_level": "NORMAL"})
    assert score == 1.0
    assert warnings


# RISK-09: 風險總分決定要不要退回重新配置
def _minimal_risk_state(allocation_plan, cash_ratio=0.20, market_condition=None, risk_attempt=0):
    return {
        "allocation_plan": allocation_plan,
        "allocation_summary": {"cash_ratio": cash_ratio},
        "market_condition": market_condition or {"is_large_decline": False, "volatility_level": "NORMAL"},
        "candidate_pool": [],
        "risk_attempt": risk_attempt,
        "feedback_history": [],
    }


def _high_risk_plan():
    # 單股過度集中(+2) + 同產業過度集中(+2) + 檔數太少(+1)，總分 5 分，達到門檻
    plan = _plan(A=0.25, **{f"c{i}": 0.06 for i in range(8)})
    return plan, {code: "金融" for code in plan}


def test_risk09_low_score_accepts_high_score_rejects():
    low_risk_plan = _plan(A=0.05, B=0.05)  # 分散、現金充足 -> 低分
    result_low = RiskCheckerAgent().run(_minimal_risk_state(low_risk_plan))
    assert result_low["risk_assessment"]["decision"]["status"] == ACCEPT

    high_risk_plan, sectors = _high_risk_plan()
    candidate_pool = [{"code": code, "sector": sector} for code, sector in sectors.items()]
    state = _minimal_risk_state(high_risk_plan, cash_ratio=0.20)
    state["candidate_pool"] = candidate_pool
    result_high = RiskCheckerAgent().run(state)
    assert result_high["risk_assessment"]["risk_score"] >= settings.RISK_SCORE_ACCEPT_THRESHOLD
    assert result_high["risk_assessment"]["decision"]["status"] == REJECT_NEED_ADJUSTMENT


# RISK-10: 重試次數用完後，風險再高也要放行
def test_risk10_retries_exhausted_still_accepts():
    high_risk_plan, sectors = _high_risk_plan()
    candidate_pool = [{"code": code, "sector": sector} for code, sector in sectors.items()]
    state = _minimal_risk_state(high_risk_plan, cash_ratio=0.20, risk_attempt=settings.MAX_RISK_CHECK_RETRIES)
    state["candidate_pool"] = candidate_pool
    result = RiskCheckerAgent().run(state)
    assert result["risk_assessment"]["decision"]["status"] == STILL_HIGH_BUT_ACCEPT


# RISK-11: ★ 持股結構扣分時，要真的產生加減檔的修正指令
def test_risk11_position_structure_generates_stock_count_adjustment():
    too_many = _plan(**{f"c{i}": 0.02 for i in range(35)})
    normal_market = {"is_large_decline": False, "volatility_level": "NORMAL"}
    adj_many = build_suggested_adjustments(too_many, {}, {}, 0.20, normal_market)
    assert "stock_count_adjustment" in adj_many
    assert "移除" in adj_many["stock_count_adjustment"]["action"]

    too_few = _plan(**{f"c{i}": 0.03 for i in range(15)})
    adj_few = build_suggested_adjustments(too_few, {}, {}, 0.20, normal_market)
    assert "stock_count_adjustment" in adj_few
    assert "加入" in adj_few["stock_count_adjustment"]["action"]


# RISK-12: ★ 大跌/高波動時，現金修正門檻要跟著提高到20%，不是固定10%
def test_risk12_cash_floor_rises_during_market_decline():
    plan = _plan(A=0.87)
    decline_market = {"is_large_decline": True, "volatility_level": "NORMAL"}
    normal_market = {"is_large_decline": False, "volatility_level": "NORMAL"}

    adj_decline = build_suggested_adjustments(plan, {}, {}, 0.15, decline_market)
    assert "cash" in adj_decline
    assert adj_decline["cash"]["suggested"] > settings.CASH_LOW_FOR_VOLATILE_MARKET_RATIO

    adj_normal = build_suggested_adjustments(plan, {}, {}, 0.15, normal_market)
    assert "cash" not in adj_normal
