"""對應 docs/archive/test_cases/02_strategist.txt 的測試案例（STR-01 ~ STR-14）。"""

from conftest import make_indicators, StubGeminiClient

from config import settings
from agents.strategist import (
    evaluate_hard_stop_loss,
    evaluate_overbought_sell,
    evaluate_trend_reverse_sell,
    build_stock_features,
    generate_signal_by_rules,
    _ensure_position_action,
    _ensure_position_tag,
    _ensure_breakout_seen,
    _sell_amount_from_execution,
    StrategistAgent,
    ensure_sell_has_candidate,
    ensure_no_buy_with_sell_candidate,
    _available_sell_types,
    OVERBOUGHT,
    TREND_REVERSE,
    SELL,
    BUY,
    HOLD,
    POSITION_TAG_FULL,
    POSITION_TAG_HALF_HOLD,
)


# STR-01: 硬停損：虧損超過7%，全部賣出
def test_str01_hard_stop_loss_beyond_seven_percent_sells_all():
    result = evaluate_hard_stop_loss(-0.075, POSITION_TAG_FULL)
    assert result["execution"] == "SELL_100_PERCENT"
    assert result["sell_amount"] == 1.0


# STR-02: 硬停損：虧損剛好等於-7%
def test_str02_hard_stop_loss_exactly_seven_percent_sells_all():
    result = evaluate_hard_stop_loss(settings.HARD_STOP_LOSS_FULL_TRIGGER_PCT, POSITION_TAG_FULL)
    assert result["execution"] == "SELL_100_PERCENT"


# STR-03: 硬停損：虧損介於-5%到-7%之間，賣一半
def test_str03_hard_stop_loss_between_five_and_seven_sells_half():
    result = evaluate_hard_stop_loss(-0.06, POSITION_TAG_FULL)
    assert result["execution"] == "SELL_50_PERCENT"
    assert result["sell_amount"] == settings.SELL_HALF_POSITION_RATIO


# STR-04: 硬停損：虧損剛好等於-5%
def test_str04_hard_stop_loss_exactly_five_percent_sells_half():
    result = evaluate_hard_stop_loss(settings.HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT, POSITION_TAG_FULL)
    assert result["execution"] == "SELL_50_PERCENT"


# STR-05: 硬停損：虧損不到5%，不觸發
def test_str05_small_loss_does_not_trigger_stop_loss():
    assert evaluate_hard_stop_loss(-0.03, POSITION_TAG_FULL) is None
    assert evaluate_hard_stop_loss(0.05, POSITION_TAG_FULL) is None


# STR-06: 超買賣出：只有已經持有、breakout_seen是True（曾經站上過通道）、
# 現在跌回通道內、而且部位標籤是Full才會觸發（2026-09-28再改版，見
# evaluate_overbought_sell()說明）
def test_str06_overbought_sell_only_when_held():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=0.9)
    held_result = evaluate_overbought_sell(indicators, is_held=True, position_tag=POSITION_TAG_FULL, breakout_seen=True)
    not_held_result = evaluate_overbought_sell(indicators, is_held=False, position_tag=POSITION_TAG_FULL, breakout_seen=True)
    assert held_result is not None
    assert held_result["sell_amount"] == settings.SELL_HALF_POSITION_RATIO
    assert not_held_result is None


# STR-06a: 今天還站在通道外（還沒跌回來），不觸發——強勢股貼著上軌走的期間不該被賣
def test_str06a_overbought_sell_not_triggered_while_still_above_band():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=1.1)
    assert evaluate_overbought_sell(indicators, is_held=True, position_tag=POSITION_TAG_FULL, breakout_seen=True) is None


# STR-06b: 從沒站上過通道（breakout_seen是False），今天在通道內，不算「跌回來」，不觸發
def test_str06b_overbought_sell_not_triggered_without_prior_breakout():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=0.6)
    assert evaluate_overbought_sell(indicators, is_held=True, position_tag=POSITION_TAG_FULL, breakout_seen=False) is None


# STR-06c: 倉位標籤是Half_Hold時，就算符合「跌回通道」條件也不重複觸發（見換手率修正說明）
def test_str06c_overbought_sell_suppressed_when_already_half_hold():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=0.9)
    assert evaluate_overbought_sell(indicators, is_held=True, position_tag=POSITION_TAG_HALF_HOLD, breakout_seen=True) is None


# STR-06d: 邊界案例（2026-09-28）：breakout_seen是持久化旗標，不是只比較
# 「昨天vs今天」——就算大跌日gate把評估關掉，只要之前某一天真的站上過通道、
# 而且到現在都還沒被消費掉，今天gate重開時跌回通道內一樣要能正確觸發。
# 這裡直接模擬「holding裡已經記錄breakout_seen=True（來自更早之前某天的
# 觀察，不是今天算出來的）」，驗證跨天記憶生效。
def test_str06d_breakout_seen_persists_across_gated_days():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=0.9)
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 5,
               "position_tag": POSITION_TAG_FULL, "breakout_seen": True}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=False)
    assert features["overbought_sell_candidate"] is not None


# STR-06e: 邊界案例（2026-09-28）：大跌日gate關閉時，breakout_seen的「觀察」
# 還是要照常更新（不能因為gate關閉就連記錄都不做），不然gate重開後會漏接
def test_str06e_breakout_seen_still_updates_on_large_decline_day():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=1.3)  # 今天站上通道
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 5,
               "position_tag": POSITION_TAG_FULL, "breakout_seen": False}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=True)  # gate關閉
    assert features["breakout_seen"] is True  # 觀察照常更新
    assert features["overbought_sell_candidate"] is None  # 但gate關閉，今天不會真的觸發賣出


# STR-07: 趨勢反轉：均線死叉+K線也死叉，全部賣出
def test_str07_trend_reverse_full_dead_cross_sells_all():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=40, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True, position_tag=POSITION_TAG_FULL)
    assert result["execution"] == "SELL_100_PERCENT"


# STR-08: 趨勢反轉：只有均線死叉，K線還沒死叉，賣一半
def test_str08_trend_reverse_ma_only_sells_half():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=60, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True, position_tag=POSITION_TAG_FULL)
    assert result["execution"] == "SELL_50_PERCENT"


# STR-08c（2026-10-06修正）：死叉已經砍過一次（Half_Hold），MA還是死叉、
# K還沒死叉時，不該再重複賣——這是用軌道A真實資料驗證出的bug：沒有這個
# 防護，同一筆部位會連續好幾天被複利砍半，幾天內幾乎歸零
def test_str08c_trend_reverse_half_hold_blocks_repeat_fifty_percent_sell():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=60, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True, position_tag=POSITION_TAG_HALF_HOLD)
    assert result is None


# STR-08d：即使已經是Half_Hold，只要K也死叉（新資訊，風險升級），還是要
# 允許全部賣出——這不是對同一個理由的重複觸發，不該被擋住
def test_str08d_trend_reverse_full_dead_cross_still_fires_even_when_half_hold():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=40, d=50)
    result = evaluate_trend_reverse_sell(indicators, is_held=True, position_tag=POSITION_TAG_HALF_HOLD)
    assert result["execution"] == "SELL_100_PERCENT"


# STR-08b: 邊界案例（2026-09-28）：趨勢反轉賣一半後，position_tag也要同步變
# Half_Hold，不然部位剩一半時，股價反彈站上布林通道又跌回來會被超買規則
# 誤判成全新Full部位，再砍一次剩25%
def test_str08b_trend_reverse_partial_sell_also_marks_half_hold():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=60, d=50, bb_pct_b=0.5)
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 5, "position_tag": POSITION_TAG_FULL}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == SELL
    assert signal["sell_type"] == "TREND_REVERSE"
    assert signal["execution"] == "SELL_50_PERCENT"
    assert signal["position_tag"] == POSITION_TAG_HALF_HOLD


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


# STR-15: 買進條件的「不能超買」改用%B判斷（2026-09-28換手率修正）：
# K值不高但%B已經站上通道上軌，一樣視為超買，不會生成BUY
def test_str15_buy_conditions_not_overbought_uses_bbands():
    indicators = make_indicators(close=100, ma20=102, ma60=100, k=60, d=50, bb_pct_b=1.1)
    features = build_stock_features("X", indicators, holding=None, is_large_decline_day=False)
    assert features["buy_conditions"]["not_overbought"] is False
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == HOLD


# STR-16: 最短持有天數未滿，超買/趨勢反轉候選整個不計算（硬停損不受影響，另外處理）
def test_str16_min_holding_days_suppresses_technical_sell_candidates():
    # 同時符合「跌回通道內」的超買賣出跟死叉的趨勢反轉
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=95, d=99, bb_pct_b=0.9)
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 1,
               "position_tag": POSITION_TAG_FULL, "breakout_seen": True}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=False)
    assert features["overbought_sell_candidate"] is None
    assert features["trend_reverse_sell_candidate"] is None


# STR-17: 持有天數足夠時，超買候選正常觸發
def test_str17_min_holding_days_satisfied_allows_technical_sell():
    indicators = make_indicators(close=90, ma20=90, ma60=100, k=95, d=99, bb_pct_b=0.9)
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 3,
               "position_tag": POSITION_TAG_FULL, "breakout_seen": True}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=False)
    assert features["overbought_sell_candidate"] is not None


# STR-18: 超買賣出觸發後，輸出的position_tag要變成Half_Hold、breakout_seen要
# 清空（訊號已消費），供portfolio_writer持久化
def test_str18_overbought_sell_result_sets_position_tag_half_hold():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, bb_pct_b=0.9)
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 5,
               "position_tag": POSITION_TAG_FULL, "breakout_seen": True}
    features = build_stock_features("X", indicators, holding, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == SELL
    assert signal["sell_type"] == "OVERBOUGHT"
    assert signal["position_tag"] == POSITION_TAG_HALF_HOLD
    assert signal["breakout_seen"] is False  # 訊號已經被拿來當賣出理由，消費掉了


# STR-19: 新進場（原本沒持股）的BUY，position_tag要重置成Full、breakout_seen重置成False
def test_str19_new_entry_buy_resets_position_tag_to_full():
    indicators = make_indicators(close=100, ma20=102, ma60=100, k=60, d=50, bb_pct_b=0.5)
    features = build_stock_features("X", indicators, holding=None, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == BUY
    assert signal["position_tag"] == POSITION_TAG_FULL
    assert signal["breakout_seen"] is False


# STR-20: _ensure_position_tag：LLM輸出沒有position_tag欄位時要補上，
# SELL+OVERBOUGHT或TREND_REVERSE都補Half_Hold，其他情況原樣帶入features裡的舊標籤
def test_str20_ensure_position_tag_backfills_llm_output():
    llm_sell_signal = {"action": SELL, "sell_type": "OVERBOUGHT"}
    fixed = _ensure_position_tag(llm_sell_signal, {"is_held": True, "position_tag": POSITION_TAG_FULL})
    assert fixed["position_tag"] == POSITION_TAG_HALF_HOLD

    llm_trend_reverse_signal = {"action": SELL, "sell_type": "TREND_REVERSE"}
    fixed_trend = _ensure_position_tag(llm_trend_reverse_signal, {"is_held": True, "position_tag": POSITION_TAG_FULL})
    assert fixed_trend["position_tag"] == POSITION_TAG_HALF_HOLD

    llm_hold_signal = {"action": HOLD}
    fixed_hold = _ensure_position_tag(llm_hold_signal, {"is_held": True, "position_tag": POSITION_TAG_HALF_HOLD})
    assert fixed_hold["position_tag"] == POSITION_TAG_HALF_HOLD

    already_tagged_signal = {"action": SELL, "sell_type": "OVERBOUGHT", "position_tag": POSITION_TAG_FULL}
    unchanged = _ensure_position_tag(already_tagged_signal, {"is_held": True, "position_tag": POSITION_TAG_HALF_HOLD})
    assert unchanged["position_tag"] == POSITION_TAG_FULL  # 已經有值就不覆蓋


# STR-21: _ensure_breakout_seen：LLM輸出沒有breakout_seen欄位時要補上，
# SELL+OVERBOUGHT或BUY新進場都清空成False，其他情況原樣帶入features裡的值
def test_str21_ensure_breakout_seen_backfills_llm_output():
    llm_sell_signal = {"action": SELL, "sell_type": "OVERBOUGHT"}
    fixed = _ensure_breakout_seen(llm_sell_signal, {"is_held": True, "breakout_seen": True})
    assert fixed["breakout_seen"] is False

    llm_trend_reverse_signal = {"action": SELL, "sell_type": "TREND_REVERSE"}
    fixed_trend = _ensure_breakout_seen(llm_trend_reverse_signal, {"is_held": True, "breakout_seen": True})
    assert fixed_trend["breakout_seen"] is True  # 趨勢反轉跟breakout_seen無關，原樣帶下去

    llm_new_entry_buy_signal = {"action": BUY}
    fixed_buy = _ensure_breakout_seen(llm_new_entry_buy_signal, {"is_held": False, "breakout_seen": False})
    assert fixed_buy["breakout_seen"] is False

    already_set_signal = {"action": SELL, "sell_type": "OVERBOUGHT", "breakout_seen": True}
    unchanged = _ensure_breakout_seen(already_set_signal, {"is_held": True, "breakout_seen": False})
    assert unchanged["breakout_seen"] is True  # 已經有值就不覆蓋



# ---------------------------------------------------------------------------
# BUY↔HOLD 連續 2 天確認（#6）
# ---------------------------------------------------------------------------

from agents.strategist import (
    confirm_buy_state,
    decide_buy_signal,
    _ensure_buy_hold_follows_confirmation,
    _strip_indicator_history,
)

BULLISH_DAY = {"MA20": 110, "MA60": 100, "K": 60, "D": 50, "bb_pct_b": 0.5}  # 三項全成立
BEARISH_KD_DAY = {**BULLISH_DAY, "K": 48}  # 只有 K<D 不成立


# STR-22: 連續確認：單日翻轉不算；連滿天數才切換
def test_str22_confirm_buy_state():
    assert confirm_buy_state([True, False], confirm_days=2) is True  # 只翻 1 天
    assert confirm_buy_state([True, False, False], confirm_days=2) is False  # 連 2 天 → 切換
    assert confirm_buy_state([True, False, True], confirm_days=2) is True  # 翻 1 天又回來
    assert confirm_buy_state([False, True, True, True], confirm_days=3) is True
    assert confirm_buy_state([False, True, True], confirm_days=3) is False


# STR-23: 沒有歷史時退回只看今天
def test_str23_no_history_uses_today_only():
    assert decide_buy_signal(make_indicators(close=100, ma20=110, ma60=100, k=60, d=50)) is True
    assert decide_buy_signal(make_indicators(close=100, ma20=110, ma60=100, k=48, d=50)) is False


# STR-24: 昨天 BUY、今天 K<D（第 1 天）→ 仍 BUY；連 2 天 K<D → HOLD
def test_str24_one_day_kd_flip_keeps_buy():
    today = {**make_indicators(close=100, ma20=110, ma60=100, k=48, d=50), "indicator_history": [BULLISH_DAY]}
    assert decide_buy_signal(today) is True
    today["indicator_history"] = [BULLISH_DAY, BEARISH_KD_DAY]
    assert decide_buy_signal(today) is False


# STR-25: 規則版用確認後的結果：今天三項全成立但昨天不成立 → 還沒確認，HOLD
def test_str25_rule_signal_follows_confirmation():
    indicators = {**make_indicators(close=100, ma20=110, ma60=100, k=60, d=50), "indicator_history": [BEARISH_KD_DAY]}
    features = build_stock_features("2330", indicators, holding=None, is_large_decline_day=False)
    assert features["buy_conditions_met_count"] == 3
    assert features["buy_signal_active"] is False
    assert generate_signal_by_rules("2330", features)["action"] == HOLD


# STR-26: LLM 的 BUY／HOLD 跟確認結果不同 → 校正並註明；SELL 不動
def test_str26_llm_buy_hold_corrected_to_confirmation():
    features = {"buy_signal_active": False}
    corrected = _ensure_buy_hold_follows_confirmation({"action": BUY, "reasoning": "三條件滿足"}, features)
    assert corrected["action"] == HOLD
    assert "連續" in corrected["reasoning"]
    sell = {"action": SELL, "reasoning": "超買"}
    assert _ensure_buy_hold_follows_confirmation(sell, features) == sell


# STR-27: 提示詞不放指標歷史（省 token），原本的 features 不被改動
def test_str27_prompt_strips_indicator_history():
    features = {"A": {"indicators": {"K": 60, "indicator_history": [BULLISH_DAY]}, "is_held": False}}
    stripped = _strip_indicator_history(features)
    assert "indicator_history" not in stripped["A"]["indicators"]
    assert "indicator_history" in features["A"]["indicators"]


# ---------------------------------------------------------------------------
# 賣後記憶（#25）
# ---------------------------------------------------------------------------

from utils.rules.reentry_cooldown import is_in_reentry_cooldown, update_reentry_cooldown_tracker  # noqa: E402

BUY_READY = make_indicators(close=100, ma20=110, ma60=100, k=60, d=50)  # 三項全成立、沒有歷史＝只看今天


def _held(position_tag: str, avg_cost: float = 100.0) -> dict:
    return {"shares": 1000, "avg_cost": avg_cost, "holding_days": 10, "position_tag": position_tag,
            "breakout_seen": False}


# STR-28: 已減碼過（Half_Hold）不再做 -5% 減碼，只剩 -7% 全賣
def test_str28_half_hold_skips_partial_stop_loss():
    assert evaluate_hard_stop_loss(-0.06, POSITION_TAG_HALF_HOLD) is None
    assert evaluate_hard_stop_loss(-0.075, POSITION_TAG_HALF_HOLD)["execution"] == "SELL_100_PERCENT"


# STR-29: Full 部位停損減碼後標成 Half_Hold，隔天同樣 -6% 不會再砍（2303 10/07–10/12 案例）
def test_str29_partial_stop_loss_marks_half_hold():
    state = {
        "date": "2026-10-07",
        "market_data": {"2303": make_indicators(close=94, ma20=110, ma60=100, k=40, d=50)},
        "current_holdings": {"2303": _held(POSITION_TAG_FULL)},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": [],
        "decision_sources": {},
    }
    signal = StrategistAgent(gemini_client=StubGeminiClient()).run(state)["signal_analysis"]["2303"]
    assert signal["execution"] == "SELL_50_PERCENT"
    assert signal["position_tag"] == POSITION_TAG_HALF_HOLD


# STR-30: block：Half_Hold 持股遇到 BUY → HOLD，理由寫明；Full 持股照常 BUY
def test_str30_block_policy_turns_half_hold_buy_into_hold(monkeypatch):
    monkeypatch.setattr(settings, "HALF_HOLD_ADD_ON_POLICY", settings.HALF_HOLD_ADD_ON_BLOCK)
    half_hold = build_stock_features("X", BUY_READY, _held(POSITION_TAG_HALF_HOLD), is_large_decline_day=False)
    signal = generate_signal_by_rules("X", half_hold)
    assert half_hold["buy_signal_active"] is False
    assert signal["action"] == HOLD and "Half_Hold" in signal["reasoning"]
    full = build_stock_features("X", BUY_READY, _held(POSITION_TAG_FULL), is_large_decline_day=False)
    assert generate_signal_by_rules("X", full)["action"] == BUY


# STR-31: rearm：Half_Hold 持股 BUY 加碼時標籤改回 Full、清空 breakout_seen（規則版與 LLM 版一致）
def test_str31_rearm_policy_resets_tag_on_add_on(monkeypatch):
    monkeypatch.setattr(settings, "HALF_HOLD_ADD_ON_POLICY", settings.HALF_HOLD_ADD_ON_REARM)
    holding = {**_held(POSITION_TAG_HALF_HOLD), "breakout_seen": True}
    features = build_stock_features("X", BUY_READY, holding, is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == BUY
    assert signal["position_tag"] == POSITION_TAG_FULL and signal["breakout_seen"] is False
    llm_signal = _ensure_breakout_seen(_ensure_position_tag({"action": BUY}, features), features)
    assert llm_signal["position_tag"] == POSITION_TAG_FULL and llm_signal["breakout_seen"] is False


# STR-32: allow：Half_Hold 持股照常 BUY，標籤不動
def test_str32_allow_policy_keeps_half_hold_tag(monkeypatch):
    monkeypatch.setattr(settings, "HALF_HOLD_ADD_ON_POLICY", settings.HALF_HOLD_ADD_ON_ALLOW)
    features = build_stock_features("X", BUY_READY, _held(POSITION_TAG_HALF_HOLD), is_large_decline_day=False)
    signal = generate_signal_by_rules("X", features)
    assert signal["action"] == BUY and signal["position_tag"] == POSITION_TAG_HALF_HOLD


# STR-33: 冷卻期：10/13（週二）全賣、N=3 → 10/14～10/16 冷卻，10/19（週一）解除
def test_str33_reentry_cooldown_counts_trading_days(monkeypatch):
    monkeypatch.setattr(settings, "REENTRY_COOLDOWN_TRADING_DAYS", 3)
    tracker = {"2303": "2026-10-13"}
    assert is_in_reentry_cooldown("2303", tracker, "2026-10-16") is True
    assert is_in_reentry_cooldown("2303", tracker, "2026-10-19") is False
    assert is_in_reentry_cooldown("2330", tracker, "2026-10-14") is False


# STR-34: 冷卻中沒持股 → BUY 改 HOLD；有持股不受冷卻影響
def test_str34_cooldown_blocks_only_new_entry():
    not_held = build_stock_features("X", BUY_READY, None, is_large_decline_day=False, in_reentry_cooldown=True)
    assert generate_signal_by_rules("X", not_held)["action"] == HOLD
    held = build_stock_features("X", BUY_READY, _held(POSITION_TAG_FULL), False, in_reentry_cooldown=True)
    assert generate_signal_by_rules("X", held)["action"] == BUY


# STR-35: tracker 記下今天全賣的股票（賣一半不記），冷卻期過了就刪掉
def test_str35_tracker_records_full_exits_and_drops_expired(monkeypatch):
    monkeypatch.setattr(settings, "REENTRY_COOLDOWN_TRADING_DAYS", 3)
    signals = {
        "A": {"action": SELL, "position_action": {"sell_amount": 1.0}},
        "B": {"action": SELL, "position_action": {"sell_amount": 0.5}},
    }
    tracker = update_reentry_cooldown_tracker({"OLD": "2026-10-07", "RECENT": "2026-10-16"}, signals, "2026-10-19")
    assert tracker == {"RECENT": "2026-10-16", "A": "2026-10-19"}


# STR-36: BUY 的 %B 門檻跟超買賣出線分開：改成 0.9 時，%B 0.95 不買，超買賣出仍看 1.0
def test_str36_buy_pct_b_threshold_independent_of_overbought_line(monkeypatch):
    monkeypatch.setattr(settings, "BUY_MAX_PCT_B", 0.9)
    indicators = make_indicators(close=100, ma20=110, ma60=100, k=60, d=50, bb_pct_b=0.95)
    features = build_stock_features("X", indicators, None, is_large_decline_day=False)
    assert features["buy_conditions"]["not_overbought"] is False
    assert evaluate_overbought_sell(indicators, True, POSITION_TAG_FULL, breakout_seen=True) is not None


# ---------------------------------------------------------------------------
# LLM 決定先不賣（HOLD），不被校正成 BUY 加碼（#30）
# ---------------------------------------------------------------------------


# STR-37: 有超買或死叉賣出候選、LLM 給 HOLD → 維持 HOLD；沒有候選時照常校正成 BUY
def test_str37_llm_hold_kept_when_sell_candidate_exists():
    llm_hold = {"action": HOLD, "reasoning": "超買但動能仍強，先不賣"}
    for candidate_key in ("overbought_sell_candidate", "trend_reverse_sell_candidate"):
        features = {"buy_signal_active": True, candidate_key: {"action": "SELL_50_PERCENT", "sell_amount": 0.5}}
        assert _ensure_buy_hold_follows_confirmation(llm_hold, features) == llm_hold

    no_candidate = {"buy_signal_active": True, "overbought_sell_candidate": None, "trend_reverse_sell_candidate": None}
    assert _ensure_buy_hold_follows_confirmation(llm_hold, no_candidate)["action"] == BUY


class _LlmSaysHoldClient:
    """假 LLM：先拿規則版結果，再把每檔都改成 HOLD（模擬 LLM 決定不執行超買賣出）。"""

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        result = fallback_fn()
        for signal in result["signal_analysis"].values():
            signal["action"] = HOLD
            signal.pop("position_action", None)
            signal.pop("sell_type", None)
        return result, "llm"


# STR-38: ★ 跨函式：持股站上通道後跌回（超買候選），BUY 三條件也成立，LLM 給 HOLD → 最終 HOLD、不加碼
def test_str38_strategist_keeps_llm_hold_with_overbought_candidate():
    bullish_inside_band = {**BULLISH_DAY, "bb_pct_b": 0.95}
    indicators = {
        **make_indicators(close=100, ma20=110, ma60=100, k=60, d=50, bb_pct_b=0.95),
        "indicator_history": [bullish_inside_band, bullish_inside_band],
    }
    holding = {"shares": 1000, "avg_cost": 100.0, "holding_days": 10, "position_tag": POSITION_TAG_FULL, "breakout_seen": True}
    state = {
        "market_data": {"2882": indicators},
        "current_holdings": {"2882": holding},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": ["2882"],
        "decision_sources": {},
    }

    features = build_stock_features("2882", indicators, holding, is_large_decline_day=False)
    assert features["overbought_sell_candidate"] and features["buy_signal_active"]  # 情境成立：兩個訊號同時存在

    signal = StrategistAgent(gemini_client=_LlmSaysHoldClient()).run(state)["signal_analysis"]["2882"]
    assert signal["action"] == HOLD


# STR-39: 候補股也要有信號：Allocator 補檔數時依信號挑，不能買沒分析過的股票
def test_str39_bench_stocks_get_signals():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)
    state = {
        "market_data": {"2881": indicators, "2882": indicators},
        "current_holdings": {},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": ["2881"],
        "bench_stocks": ["2882"],
        "decision_sources": {},
    }

    signals = StrategistAgent(gemini_client=StubGeminiClient()).run(state)["signal_analysis"]

    assert set(signals) == {"2881", "2882"}


class _LlmAddsExtraCodesClient:
    """假 LLM：先拿規則版結果，再多塞沒送審的代號（模擬 LLM 自作主張多回）。"""

    def __init__(self, extra_signals: dict) -> None:
        self.extra_signals = extra_signals

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        result = fallback_fn()
        result["signal_analysis"].update(self.extra_signals)
        return result, "llm"


def _state_with_stop_loss_holding() -> dict:
    return {
        "market_data": {
            "2303": make_indicators(close=90, ma20=110, ma60=100, k=40, d=50),  # 虧 10%，觸發硬停損
            "2881": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50),
        },
        "current_holdings": {"2303": _held(POSITION_TAG_FULL)},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": ["2881"],
        "decision_sources": {},
    }


# STR-40: LLM 多回停損股代號、給 BUY → 結果仍是硬停損賣出，LLM 不能覆蓋
def test_str40_llm_cannot_override_hard_stop_loss():
    llm_buy = {"action": BUY, "confidence": 0.9, "reasoning": "反彈在即，加碼"}
    agent = StrategistAgent(gemini_client=_LlmAddsExtraCodesClient({"2303": llm_buy}))

    signal = agent.run(_state_with_stop_loss_holding())["signal_analysis"]["2303"]

    assert signal["action"] == SELL
    assert signal["sell_type"] == "HARD_STOP_LOSS"
    assert signal["execution"] == "SELL_100_PERCENT"


# STR-41: LLM 回傳不在送審名單的代號 → 丟棄，並記進 errors（main.py 轉成 RunEventLog 事件）
def test_str41_unrequested_llm_codes_are_dropped_and_logged():
    llm_buy = {"action": BUY, "confidence": 0.9, "reasoning": "看好"}
    agent = StrategistAgent(gemini_client=_LlmAddsExtraCodesClient({"9999": llm_buy, "2303": llm_buy}))

    result = agent.run(_state_with_stop_loss_holding())

    assert set(result["signal_analysis"]) == {"2303", "2881"}
    assert len(result["errors"]) == 1
    assert "9999" in result["errors"][0] and "2303" in result["errors"][0]


# STR-42: 同一代號 LLM 給 BUY、強制決定給硬停損 SELL → 合併後以停損為準
def test_str42_merge_signals_forced_decision_wins():
    from agents.strategist import merge_signals

    llm_signals = {"2303": {"action": BUY, "reasoning": "反彈在即"}, "2881": {"action": HOLD, "reasoning": "觀望"}}
    forced = {"2303": {"action": SELL, "sell_type": "HARD_STOP_LOSS", "execution": "SELL_100_PERCENT"}}

    merged = merge_signals(llm_signals, forced)

    assert merged["2303"]["action"] == SELL
    assert merged["2303"]["sell_type"] == "HARD_STOP_LOSS"
    assert merged["2881"]["action"] == HOLD


class _LlmSaysSellClient:
    """假 LLM：每檔都回 SELL，可指定 sell_type（None＝不填），模擬 LLM 自己決定賣。"""

    def __init__(self, sell_type: str | None) -> None:
        self.sell_type = sell_type

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        result = fallback_fn()
        for code in result["signal_analysis"]:
            signal = {"action": SELL, "confidence": 0.8, "execution": "SELL_100_PERCENT", "reasoning": "想賣"}
            if self.sell_type:
                signal["sell_type"] = self.sell_type
            result["signal_analysis"][code] = signal
        return result, "llm"


def _single_holding_state(code: str, indicators: dict, holding: dict) -> dict:
    return {
        "market_data": {code: indicators},
        "current_holdings": {code: holding},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": [code],
        "decision_sources": {},
    }


# STR-43: 沒有超買／死叉候選，LLM 給 SELL → 校正成 HOLD、不帶賣出比例，並記進 errors
def test_str43_llm_sell_without_candidate_becomes_hold():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)
    state = _single_holding_state("2881", indicators, _held(POSITION_TAG_FULL))
    assert not _available_sell_types(build_stock_features("2881", indicators, _held(POSITION_TAG_FULL), False))

    result = StrategistAgent(gemini_client=_LlmSaysSellClient(OVERBOUGHT)).run(state)
    signal = result["signal_analysis"]["2881"]

    assert signal["action"] == HOLD
    assert "position_action" not in signal and "sell_type" not in signal
    assert any("2881" in error and "HOLD" in error for error in result["errors"])


# STR-44: 有超買候選、LLM 的 SELL 沒填 sell_type → 補成 OVERBOUGHT、標 Half_Hold，不留 Full
def test_str44_llm_sell_without_sell_type_is_not_tagged_full():
    bullish_inside_band = {**BULLISH_DAY, "bb_pct_b": 0.95}
    indicators = {
        **make_indicators(close=100, ma20=110, ma60=100, k=60, d=50, bb_pct_b=0.95),
        "indicator_history": [bullish_inside_band, bullish_inside_band],
    }
    holding = {**_held(POSITION_TAG_FULL), "breakout_seen": True}
    assert _available_sell_types(build_stock_features("2882", indicators, holding, False)) == [OVERBOUGHT]

    result = StrategistAgent(gemini_client=_LlmSaysSellClient(None)).run(
        _single_holding_state("2882", indicators, holding)
    )
    signal = result["signal_analysis"]["2882"]

    assert signal["action"] == SELL
    assert signal["sell_type"] == OVERBOUGHT
    assert signal["position_tag"] == POSITION_TAG_HALF_HOLD
    assert any("2882" in error for error in result["errors"])


# STR-45: 有候選且 sell_type 對得上 → 原樣保留，不記錄；硬停損（沒有 features）不動
def test_str45_valid_llm_sell_and_forced_sell_untouched():
    features = {"overbought_sell_candidate": None, "trend_reverse_sell_candidate": {"execution": "SELL_50_PERCENT"}}
    llm_sell = {"action": SELL, "sell_type": TREND_REVERSE, "reasoning": "死叉"}
    assert ensure_sell_has_candidate(llm_sell, features) == (llm_sell, None)

    forced = {"action": SELL, "sell_type": "HARD_STOP_LOSS", "reasoning": "停損"}
    assert ensure_sell_has_candidate(forced, {}) == (forced, None)


# STR-46: 持股 BUY 已確認、沒有賣出候選，LLM 給 SELL → 退到 HOLD，不能被 BUY 確認規則翻成加碼
def test_str46_llm_sell_without_candidate_stays_hold_when_buy_active():
    holding = _held(POSITION_TAG_FULL)
    features = build_stock_features("2330", BUY_READY, holding, is_large_decline_day=False)
    assert features["buy_signal_active"] and not _available_sell_types(features)  # 情境成立

    result = StrategistAgent(gemini_client=_LlmSaysSellClient(None)).run(
        _single_holding_state("2330", BUY_READY, holding)
    )

    assert result["signal_analysis"]["2330"]["action"] == HOLD


class _LlmSaysBuyClient:
    """假 LLM：每檔都回 BUY，模擬 LLM 無視賣出候選要加碼（探針 S1、S7）。"""

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        result = fallback_fn()
        for code in result["signal_analysis"]:
            result["signal_analysis"][code] = {"action": BUY, "confidence": 0.9, "reasoning": "動能強，加碼"}
        return result, "llm"


def _overbought_with_buy_active() -> tuple[dict, dict]:
    bullish_inside_band = {**BULLISH_DAY, "bb_pct_b": 0.95}
    indicators = {
        **make_indicators(close=100, ma20=110, ma60=100, k=60, d=50, bb_pct_b=0.95),
        "indicator_history": [bullish_inside_band, bullish_inside_band],
    }
    return indicators, {**_held(POSITION_TAG_FULL), "breakout_seen": True}


def _dead_cross_with_buy_active() -> tuple[dict, dict]:
    # 前兩天三項全成立、今天才 MA 死叉：確認規則要連 2 天不成立才轉 HOLD，所以 BUY 仍確認中
    indicators = {
        **make_indicators(close=100, ma20=95, ma60=100, k=60, d=50),
        "indicator_history": [BULLISH_DAY, BULLISH_DAY],
    }
    return indicators, _held(POSITION_TAG_FULL)


# STR-47: 有超買候選（且買進確認成立）、LLM 給 BUY → HOLD，記進 errors
def test_str47_llm_buy_with_overbought_candidate_becomes_hold():
    indicators, holding = _overbought_with_buy_active()
    features = build_stock_features("2882", indicators, holding, is_large_decline_day=False)
    assert features["buy_signal_active"] and _available_sell_types(features) == [OVERBOUGHT]

    result = StrategistAgent(gemini_client=_LlmSaysBuyClient()).run(_single_holding_state("2882", indicators, holding))

    assert result["signal_analysis"]["2882"]["action"] == HOLD
    assert result["signal_analysis"]["2882"]["position_tag"] == POSITION_TAG_FULL  # 沒賣，標籤不變
    assert any("2882" in error and "BUY" in error for error in result["errors"])


# STR-48: 有死叉候選（且買進確認成立）、LLM 給 BUY → HOLD
def test_str48_llm_buy_with_trend_reverse_candidate_becomes_hold():
    indicators, holding = _dead_cross_with_buy_active()
    features = build_stock_features("2330", indicators, holding, is_large_decline_day=False)
    assert features["buy_signal_active"] and _available_sell_types(features) == [TREND_REVERSE]

    result = StrategistAgent(gemini_client=_LlmSaysBuyClient()).run(_single_holding_state("2330", indicators, holding))

    assert result["signal_analysis"]["2330"]["action"] == HOLD


# STR-49: 買進確認成立＋有賣出候選，LLM 給 BUY 或 HOLD 最後都不是 BUY；沒候選時 BUY 照放行
def test_str49_buy_confirmed_with_sell_candidate_never_ends_as_buy():
    for indicators, holding in (_overbought_with_buy_active(), _dead_cross_with_buy_active()):
        for client in (_LlmSaysBuyClient(), _LlmSaysHoldClient()):
            signal = StrategistAgent(gemini_client=client).run(_single_holding_state("X", indicators, holding))
            assert signal["signal_analysis"]["X"]["action"] != BUY

    no_candidate = {"overbought_sell_candidate": None, "trend_reverse_sell_candidate": None}
    buy = {"action": BUY, "reasoning": "加碼"}
    assert ensure_no_buy_with_sell_candidate(buy, no_candidate) == (buy, None)


# STR-50: Half_Hold 持股有死叉候選，LLM 的 BUY 自帶 Full／breakout_seen=False → HOLD，標籤與旗標照持股、不被 BUY 重置
def test_str50_corrected_buy_does_not_reset_position_tag():
    indicators = make_indicators(close=100, ma20=95, ma60=100, k=40, d=50)  # MA、KD 都死叉 → 全賣候選
    holding = {**_held(POSITION_TAG_HALF_HOLD), "breakout_seen": True}
    assert _available_sell_types(build_stock_features("2330", indicators, holding, False)) == [TREND_REVERSE]
    llm_buy = {"action": BUY, "confidence": 0.9, "reasoning": "加碼", "position_tag": POSITION_TAG_FULL,
               "breakout_seen": False}

    result = StrategistAgent(gemini_client=_LlmAddsExtraCodesClient({"2330": llm_buy})).run(
        _single_holding_state("2330", indicators, holding)
    )
    signal = result["signal_analysis"]["2330"]

    assert signal["action"] == HOLD
    assert signal["position_tag"] == POSITION_TAG_HALF_HOLD
    assert signal["breakout_seen"] is True
