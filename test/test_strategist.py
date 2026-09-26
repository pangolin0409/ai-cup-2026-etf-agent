"""對應 test/02_strategist.txt 的測試案例（STR-01 ~ STR-14）。"""

from conftest import make_indicators, StubGeminiClient

from config import settings
from agents.strategist import (
    evaluate_hard_stop_loss,
    evaluate_overbought_sell,
    evaluate_trend_reverse_sell,
    build_stock_features,
    generate_signal_by_rules,
    _ensure_position_action,
    _sell_amount_from_execution,
    StrategistAgent,
    SELL,
    BUY,
    HOLD,
)


# STR-01: 硬停損：虧損超過7%，全部賣出
def test_str01_hard_stop_loss_beyond_seven_percent_sells_all():
    result = evaluate_hard_stop_loss(-0.075)
    assert result["execution"] == "SELL_100_PERCENT"
    assert result["sell_amount"] == 1.0


# STR-02: 硬停損：虧損剛好等於-7%
def test_str02_hard_stop_loss_exactly_seven_percent_sells_all():
    result = evaluate_hard_stop_loss(settings.HARD_STOP_LOSS_FULL_TRIGGER_PCT)
    assert result["execution"] == "SELL_100_PERCENT"


# STR-03: 硬停損：虧損介於-5%到-7%之間，賣一半
def test_str03_hard_stop_loss_between_five_and_seven_sells_half():
    result = evaluate_hard_stop_loss(-0.06)
    assert result["execution"] == "SELL_50_PERCENT"
    assert result["sell_amount"] == settings.SELL_HALF_POSITION_RATIO


# STR-04: 硬停損：虧損剛好等於-5%
def test_str04_hard_stop_loss_exactly_five_percent_sells_half():
    result = evaluate_hard_stop_loss(settings.HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT)
    assert result["execution"] == "SELL_50_PERCENT"


# STR-05: 硬停損：虧損不到5%，不觸發
def test_str05_small_loss_does_not_trigger_stop_loss():
    assert evaluate_hard_stop_loss(-0.03) is None
    assert evaluate_hard_stop_loss(0.05) is None


# STR-06: 超買賣出：只有已經持有的股票才會觸發
def test_str06_overbought_sell_only_when_held():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    held_result = evaluate_overbought_sell(indicators, is_held=True)
    not_held_result = evaluate_overbought_sell(indicators, is_held=False)
    assert held_result is not None
    assert held_result["sell_amount"] == settings.SELL_HALF_POSITION_RATIO
    assert not_held_result is None


# STR-07: 趨勢反轉：均線死叉+K線也死叉，全部賣出
def test_str07_trend_reverse_full_dead_cross_sells_all():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=40, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True)
    assert result["execution"] == "SELL_100_PERCENT"


# STR-08: 趨勢反轉：只有均線死叉，K線還沒死叉，賣一半
def test_str08_trend_reverse_ma_only_sells_half():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=60, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True)
    assert result["execution"] == "SELL_50_PERCENT"


# STR-09: ★ AI判斷要賣出時，系統不能因為缺欄位而當機
def test_str09_llm_sell_signal_missing_position_action_is_patched():
    llm_style_signal = {"action": SELL, "execution": "SELL_50_PERCENT", "confidence": 0.65}
    fixed = _ensure_position_action(llm_style_signal)
    assert fixed["position_action"]["sell_amount"] == settings.SELL_HALF_POSITION_RATIO
    assert fixed["position_action"]["hold_amount"] == 0.5


# STR-10: AI回答的賣出標籤如果是完全沒看過的字串
def test_str10_unknown_execution_label_falls_back_to_half():
    assert _sell_amount_from_execution("SOMETHING_WEIRD") == settings.SELL_HALF_POSITION_RATIO


# STR-11: 規則版本來就有的資料不該被覆蓋
def test_str11_existing_position_action_not_overwritten():
    rule_based_signal = {
        "action": SELL,
        "execution": "SELL_100_PERCENT",
        "position_action": {"sell_amount": 0.5, "hold_amount": 0.5},  # 故意跟 execution 不一致，驗證不會被重算
    }
    result = _ensure_position_action(rule_based_signal)
    assert result["position_action"]["sell_amount"] == 0.5
    assert result is rule_based_signal


# STR-12: 沒有被今天選中、但目前持有的股票，不能被漏掉判斷（孤兒持股）
def test_str12_orphaned_holding_still_gets_a_signal():
    orphan_indicators = make_indicators(close=90, ma20=90, ma60=100, k=40, d=50)
    state = {
        "market_data": {"ORPHAN": orphan_indicators},
        "current_holdings": {"ORPHAN": {"shares": 1000, "avg_cost": 100.0, "holding_days": 5}},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": [],  # 今天沒選中 ORPHAN
        "decision_sources": {},
    }
    agent = StrategistAgent(gemini_client=StubGeminiClient())
    result = agent.run(state)
    assert "ORPHAN" in result["signal_analysis"]


# STR-13: 買入條件三個全滿足才會建議買進
def test_str13_all_buy_conditions_met_triggers_buy():
    indicators = make_indicators(close=100, ma20=102, ma60=100, k=60, d=50, k_90_percentile=90)
    features = build_stock_features("X", indicators, holding=None, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == BUY


# STR-14: 買入條件沒有全部滿足，只會觀望不會買進
def test_str14_partial_buy_conditions_holds():
    indicators = make_indicators(close=100, ma20=99, ma60=100, k=60, d=50, k_90_percentile=90)
    features = build_stock_features("X", indicators, holding=None, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == HOLD
