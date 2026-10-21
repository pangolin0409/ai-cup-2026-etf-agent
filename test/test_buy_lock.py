"""#27 BUY 鎖：BUY 信號的股票不准減碼（BLK-01 ~ BLK-07；BLK-07 是 ③）。限制帳版本（ADR-0013）：鎖是 Strategist 寫的第 3 級下限。

先寫測試、再寫鎖（使用者 2026-10-18 選定）。開關 settings.ALLOCATOR_BUY_LOCK_ENABLED
預設關閉＝現況，這裡一律打開來測。

- BLK-01 是鎖要解決的問題：鎖還沒寫時，第 1 天就從 700 張減到 539 張。
- BLK-02 ~ BLK-04 是護欄：鎖不能蓋過官方規則、現金、賣出訊號，鎖寫之前就通過，
  寫完之後也要繼續通過。
"""

import pytest

from conftest import make_indicators, StubGeminiClient, with_trade_limits

from config import settings
from agents.allocator import AllocatorAgent
from agents.allocator.snapshot import BUY, SELL
from agents.compliance_checker import ComplianceCheckerAgent
from agents.risk_checker import RiskCheckerAgent
from agents.strategist import StrategistAgent
from utils.settle.portfolio_writer import compute_next_holdings

ACCOUNT_VALUE = 1_000_000_000.0
STOCK_PRICE = 100.0
HIGH_CONFIDENCE = 0.9
LOW_CONFIDENCE = 0.65  # 9/22–10/16 回放：信心度在 0.9 和 0.65 之間每天跳，造成 10 筆減碼


@pytest.fixture(autouse=True)
def enable_buy_lock(monkeypatch):
    monkeypatch.setattr(settings, "ALLOCATOR_BUY_LOCK_ENABLED", True, raising=False)


def _buy_signal(confidence: float) -> dict:
    return {"action": BUY, "confidence": confidence, "position_action": {}}


def _holdings_at_weight(codes: list[str], weight: float, price: float = STOCK_PRICE) -> dict:
    """每檔持股占淨值 weight，股數取整張。"""

    lots = int(weight * ACCOUNT_VALUE / (price * settings.SHARES_PER_LOT))
    return {
        code: {"shares": lots * settings.SHARES_PER_LOT, "avg_cost": price, "holding_days": 5, "position_tag": "Full"}
        for code in codes
    }


def _invested_value(holdings: dict, market_data: dict) -> float:
    return sum(h["shares"] * market_data[code]["order_sizing_close"] for code, h in holdings.items())


def _run_allocator(signal_analysis: dict, holdings: dict, market_data: dict, layer2_scores: dict) -> dict:
    state = {
        "signal_analysis": signal_analysis,
        "current_holdings": holdings,
        "market_data": market_data,
        "account_value": ACCOUNT_VALUE,
        "current_cash": ACCOUNT_VALUE - _invested_value(holdings, market_data),
        "stock_details": {},
        "candidate_pool": [{"code": code, "sector": "測試"} for code in market_data],
        "semiconductor_risk_off": {"active": False},
    }
    return AllocatorAgent(layer2_scores_loader=lambda: layer2_scores).run(with_trade_limits(state))


# BLK-01：★ A 連 5 天都是 BUY，信心度 0.9↔0.65 每天跳 → 5 天內一股都不賣
def test_blk01_buy_signal_never_reduced_when_confidence_flips_for_five_days():
    codes = [f"S{i:02d}" for i in range(12)]
    market_data = {code: make_indicators(close=STOCK_PRICE, ma20=STOCK_PRICE, ma60=STOCK_PRICE, k=50, d=50) for code in codes}
    layer2_scores = {code: 50.0 for code in codes}
    holdings = _holdings_at_weight(codes, weight=0.07)
    daily_confidence_of_a = [LOW_CONFIDENCE, HIGH_CONFIDENCE, LOW_CONFIDENCE, HIGH_CONFIDENCE, LOW_CONFIDENCE]

    for day, confidence_of_a in enumerate(daily_confidence_of_a, start=1):
        signal_analysis = {code: _buy_signal(HIGH_CONFIDENCE) for code in codes}
        signal_analysis["S00"] = _buy_signal(confidence_of_a)
        result = _run_allocator(signal_analysis, holdings, market_data, layer2_scores)

        shares_before = holdings["S00"]["shares"]
        shares_after = result["allocation_plan"]["S00"]["target_shares"]
        assert shares_after >= shares_before, f"第 {day} 天 BUY 卻減碼：{shares_before} → {shares_after}"

        holdings = compute_next_holdings(holdings, result["allocation_plan"], market_data, "ACCEPT", signal_analysis)


# BLK-02：★ 鎖住的股票漲破單股上限 10% → 官方規則優先，照樣減碼，合規不報單股超限
def test_blk02_single_stock_limit_overrides_buy_lock():
    codes = [f"S{i:02d}" for i in range(12)]
    market_data = {code: make_indicators(close=STOCK_PRICE, ma20=STOCK_PRICE, ma60=STOCK_PRICE, k=50, d=50) for code in codes}
    holdings = _holdings_at_weight(codes, weight=0.07)
    holdings["S00"] = _holdings_at_weight(["S00"], weight=0.13)["S00"]  # 大漲後占 13%，超過 10% 上限
    signal_analysis = {code: _buy_signal(HIGH_CONFIDENCE) for code in codes}

    result = _run_allocator(signal_analysis, holdings, market_data, {code: 50.0 for code in codes})

    target_weight = result["allocation_plan"]["S00"]["target_shares"] * STOCK_PRICE / ACCOUNT_VALUE
    assert result["allocation_plan"]["S00"]["target_shares"] < holdings["S00"]["shares"]
    assert target_weight <= settings.OTHER_STOCK_ALLOCATION_LIMIT + settings.ROUNDING_TOLERANCE

    compliance = ComplianceCheckerAgent().run(
        {
            "allocation_plan": result["allocation_plan"],
            "allocation_summary": result["allocation_summary"],
            "candidate_pool": [{"code": code, "sector": "測試"} for code in codes],
            "active_etf_holdings": {},
            "compliance_attempt": 0,
        }
    )
    single_stock_check = compliance["compliance_check"]["checks"].get("single_stock_limit", {})
    assert single_stock_check.get("status", "PASS") == "PASS"


# BLK-03：★ 全部都是 BUY、持股已占 99%，又有新股要買 → 現金不能變負數，風控不報現金不足
def test_blk03_cash_never_negative_when_all_positions_locked():
    held_codes = [f"S{i:02d}" for i in range(11)]
    new_code = "NEW"
    codes = held_codes + [new_code]
    market_data = {code: make_indicators(close=STOCK_PRICE, ma20=STOCK_PRICE, ma60=STOCK_PRICE, k=50, d=50) for code in codes}
    holdings = _holdings_at_weight(held_codes, weight=0.09)  # 11 檔 × 9% = 99%
    signal_analysis = {code: _buy_signal(HIGH_CONFIDENCE) for code in codes}

    result = _run_allocator(signal_analysis, holdings, market_data, {code: 50.0 for code in codes})

    assert result["basic_check"]["cash_not_negative"] is True
    assert result["allocation_summary"]["cash_ratio"] >= settings.CASH_SAFETY_TARGET_MIN - settings.ROUNDING_TOLERANCE

    risk = RiskCheckerAgent().run(
        {
            "allocation_plan": result["allocation_plan"],
            "allocation_summary": result["allocation_summary"],
            "market_condition": {"is_large_decline": False, "volatility_level": "NORMAL"},
            "candidate_pool": [{"code": code, "sector": f"產業{i}"} for i, code in enumerate(codes)],
            "risk_attempt": 0,
            "feedback_history": [],
        }
    )
    assert "cash" not in risk["risk_assessment"].get("suggested_adjustments", {})


# BLK-04：★ 昨天 BUY、今天死叉轉 SELL → 鎖當天解除，Strategist → Allocator 照常賣
def test_blk04_lock_released_on_the_day_signal_turns_sell():
    codes = ["A", "B"]
    holdings = _holdings_at_weight(codes, weight=0.30)
    market_data_today = {
        "A": make_indicators(close=90, ma20=90, ma60=100, k=40, d=50, average_price=90),  # 死叉，趨勢反轉
        "B": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50),
    }
    strategist_result = StrategistAgent(gemini_client=StubGeminiClient()).run(
        {
            "market_data": market_data_today,
            "current_holdings": holdings,
            "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
            "selected_stocks": codes,
            "decision_sources": {},
        }
    )
    signal_analysis = strategist_result["signal_analysis"]
    assert signal_analysis["A"]["action"] == SELL

    result = _run_allocator(signal_analysis, holdings, market_data_today, {"A": 50.0, "B": 50.0})

    assert result["allocation_plan"]["A"]["target_shares"] < holdings["A"]["shares"]


# BLK-07：③ 開關打開，確認是 BUY 但當天只滿足 2 項條件 → 信心度 0.65 改成 0.90；關閉時維持 0.65
def test_blk07_confirmed_buy_gets_fixed_confidence_only_when_enabled(monkeypatch):
    from agents.strategist import _ensure_confirmed_buy_confidence

    signal = {"action": BUY, "confidence": 0.65}
    features = {"buy_signal_active": True}

    monkeypatch.setattr(settings, "CONFIRMED_BUY_CONFIDENCE_ENABLED", True)
    assert _ensure_confirmed_buy_confidence(signal, features)["confidence"] == 0.90
    assert _ensure_confirmed_buy_confidence({"action": "HOLD", "confidence": 0.65}, features)["confidence"] == 0.65

    monkeypatch.setattr(settings, "CONFIRMED_BUY_CONFIDENCE_ENABLED", False)
    assert _ensure_confirmed_buy_confidence(signal, features)["confidence"] == 0.65
