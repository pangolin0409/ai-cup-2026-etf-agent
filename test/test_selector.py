"""對應 docs/archive/test_cases/01_selector.txt 的測試案例（SEL-01 ~ SEL-09，通用工具函數部分）。

SEL-10 ~ SEL-14（classify_signal_strength、select_stocks_by_rules，舊版
MA/KD+歷史報酬選股策略）已隨該策略一起刪除，原文：
git show 4e96063:agents/_archive/test_selector_old_ma_kd_strategy.py。2026-09-24 之後新增的
Selector 每日流程（Layer3輸出讀取、當日安全閥、候補遞補）測試，接在本檔
SEL-09 後面，不佔用 SEL 編號（不屬於原始 01_selector.txt 規格書涵蓋範圍）。
"""

import json

from conftest import make_indicators

from config import settings
from utils.data.active_etf import calculate_crowdedness
from agents.selector import (
    SelectorAgent,
    apply_daily_avoidance_check,
    apply_semiconductor_risk_off_swap,
    backfill_from_official_universe,
    backfill_from_stage2_ranking,
    calculate_credibility_weighted_return,
    is_excluded_by_avoidance_rules,
    load_layer3_final_selection,
)


def _etf_holdings(n_total: int, n_containing_code: int, code: str = "2330") -> dict:
    holdings = {}
    for i in range(n_total):
        top10 = {code: 0.10} if i < n_containing_code else {"OTHER": 0.10}
        holdings[f"ETF{i}"] = top10
    return holdings


# SEL-01: 極端擁擠股票要被標記出來
def test_sel01_extreme_crowdedness_flagged():
    holdings = _etf_holdings(22, 21, "2330")
    result = calculate_crowdedness("2330", holdings)
    assert result["etf_count"] == 21
    assert result["etf_ratio"] == 0.95
    assert result["is_crowded"] is True


# SEL-02: 完全乾淨的股票不該被標記
def test_sel02_clean_stock_not_flagged():
    holdings = _etf_holdings(22, 0, "2330")
    result = calculate_crowdedness("2330", holdings)
    assert result["etf_count"] == 0
    assert result["average_weight"] == 0.0
    assert result["is_crowded"] is False


# SEL-03: 擁擠比例剛好卡在門檻線上（>= 判斷，不是 >）
def test_sel03_crowdedness_exactly_at_threshold():
    # 20 檔 ETF，9 檔含有該股票 -> ratio = 0.45，剛好等於門檻
    holdings = _etf_holdings(20, 9, "2330")
    result = calculate_crowdedness("2330", holdings)
    assert result["etf_ratio"] == settings.ACTIVE_ETF_CROWDEDNESS_HIGH_RATIO
    assert result["is_crowded"] is True


# SEL-04: 沒有主動型ETF資料時不該讓系統當機
def test_sel04_empty_etf_holdings_no_crash():
    result = calculate_crowdedness("2330", {})
    assert result["etf_count"] == 0
    assert result["etf_ratio"] == 0.0
    assert result["is_crowded"] is False


# SEL-05: 交易次數太少的股票，報酬率要打折
def test_sel05_low_trade_count_discounts_return():
    historical_return = {"7769": {"return_pct": 140.0, "trades": 6}}
    weighted = calculate_credibility_weighted_return("7769", historical_return)
    assert weighted == round(140.0 * (6 / settings.RETURN_CREDIBILITY_TRADES_FULL), 2)
    assert weighted < 140.0


# SEL-06: 交易次數達到或超過滿分門檻，報酬率不打折
def test_sel06_trade_count_credibility_caps_at_one():
    full = settings.RETURN_CREDIBILITY_TRADES_FULL
    at_cap = calculate_credibility_weighted_return("A", {"A": {"return_pct": 100.0, "trades": full}})
    above_cap = calculate_credibility_weighted_return("B", {"B": {"return_pct": 100.0, "trades": full + 10}})
    assert at_cap == 100.0
    assert above_cap == 100.0  # 不會超過原始值


# SEL-07: 查不到報酬率資料的股票，當作0分處理
def test_sel07_missing_return_record_defaults_to_zero():
    weighted = calculate_credibility_weighted_return("UNKNOWN", {})
    assert weighted == 0.0


# SEL-08: K值超買的股票要被排除
def test_sel08_overbought_excluded():
    indicators = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    excluded, reason = is_excluded_by_avoidance_rules(indicators)
    assert excluded is True
    assert "超買" in reason


# SEL-09: 近期連續下跌剛好-5%要被排除（<= 判斷）
def test_sel09_recent_decline_exactly_five_percent_excluded():
    indicators = make_indicators(
        close=95, ma20=100, ma60=100, k=50, d=50, recent_3day_change_pct=-0.05
    )
    excluded, reason = is_excluded_by_avoidance_rules(indicators)
    assert excluded is True
    assert "下跌" in reason


# --- 2026-09-24 之後：新版每日流程（讀 Layer3 輸出 + 當日安全閥 + 候補遞補） ---


def test_load_layer3_final_selection_missing_file_raises_clear_error(tmp_path, monkeypatch):
    """找不到 layer3_final_selection.json 要大聲失敗，不能悄悄退回空名單。"""

    monkeypatch.setattr(settings, "LAYER3_FINAL_SELECTION_PATH", tmp_path / "not_exists.json")
    try:
        load_layer3_final_selection()
        assert False, "應該要拋出 FileNotFoundError"
    except FileNotFoundError as exc:
        assert "run_layer1.py" in str(exc)


def test_apply_daily_avoidance_check_splits_passed_and_excluded():
    market_data = {
        "2330": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50),  # 正常
        "2317": make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90),  # 超買
    }
    result = apply_daily_avoidance_check(["2330", "2317"], market_data)
    assert result["passed"] == ["2330"]
    assert "超買" in result["excluded"]["2317"]


def test_apply_daily_avoidance_check_missing_market_data_excluded_with_reason():
    result = apply_daily_avoidance_check(["9999"], market_data={})
    assert result["passed"] == []
    assert "查無今日市場數據" in result["excluded"]["9999"]


def test_backfill_from_stage2_ranking_fills_up_to_target_min():
    passed_codes = ["A", "B"]  # 只剩2檔，低於target_min
    stage2_ranked_codes = ["A", "B", "C", "D", "E"]
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in "CDE"}
    result = backfill_from_stage2_ranking(
        passed_codes, stage2_ranked_codes, unavailable_codes=set(), market_data=market_data, target_min=4
    )
    assert result["selected"] == ["A", "B", "C", "D"]
    assert result["backfilled"] == ["C", "D"]


def test_backfill_from_stage2_ranking_skips_unavailable_codes():
    """不能把「今天已經被踢掉」或「Active Share排除」的股票拿來候補。"""

    passed_codes = ["A"]
    stage2_ranked_codes = ["A", "B", "C"]  # B是今天被踢掉的，該跳過
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in "BC"}
    result = backfill_from_stage2_ranking(
        passed_codes, stage2_ranked_codes, unavailable_codes={"B"}, market_data=market_data, target_min=2
    )
    assert result["selected"] == ["A", "C"]
    assert "B" not in result["selected"]


def test_backfill_from_stage2_ranking_candidate_itself_must_pass_avoidance_check():
    """候補股一樣要先通過當日安全閥，不是排名夠前就無條件遞補。"""

    passed_codes = ["A"]
    stage2_ranked_codes = ["A", "B", "C"]
    market_data = {
        "B": make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90),  # 超買，該跳過
        "C": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50),
    }
    result = backfill_from_stage2_ranking(
        passed_codes, stage2_ranked_codes, unavailable_codes=set(), market_data=market_data, target_min=2
    )
    assert result["selected"] == ["A", "C"]
    assert result["backfilled"] == ["C"]


def test_backfill_from_stage2_ranking_stops_once_target_min_reached():
    passed_codes = ["A"]
    stage2_ranked_codes = ["A", "B", "C", "D"]
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in "BCD"}
    result = backfill_from_stage2_ranking(
        passed_codes, stage2_ranked_codes, unavailable_codes=set(), market_data=market_data, target_min=2
    )
    assert result["selected"] == ["A", "B"]  # 湊到2檔就停，不會連D都補進來


def _write_layer3_fixture(tmp_path, monkeypatch, selected_codes, stage2_codes):
    """把 SelectorAgent.run() 需要的三份 Layer3 輸出檔寫到 tmp_path，並把
    settings 的路徑指過去，讓測試不依賴真的 stock_selection/output/ 內容。
    """

    final_selection_path = tmp_path / "layer3_final_selection.json"
    final_selection_path.write_text(
        json.dumps({"selected_codes": selected_codes}),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "LAYER3_FINAL_SELECTION_PATH", final_selection_path)

    stage2_path = tmp_path / "layer3_stage2_result.json"
    stage2_path.write_text(
        json.dumps(
            {
                "final_ranking": [
                    {"code": code, "adjusted_priority": i + 1}
                    for i, code in enumerate(stage2_codes)
                ]
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "LAYER3_STAGE2_RESULT_PATH", stage2_path)

    stage1_path = tmp_path / "layer3_stage1_result.json"
    stage1_path.write_text(json.dumps([]), encoding="utf-8")
    monkeypatch.setattr(settings, "LAYER3_STAGE1_RESULT_PATH", stage1_path)


# --- SelectorAgent.run() 整合測試 ---


def test_selector_agent_no_exclusions_keeps_layer3_selection_unchanged(tmp_path, monkeypatch):
    codes = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=codes, stage2_codes=codes)

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in codes}
    state = {"market_data": market_data, "decision_sources": {}}

    result = SelectorAgent().run(state)
    assert result["selected_stocks"] == codes
    assert result["decision_sources"]["selector"] == "deterministic_layer3"
    assert all("reason" in detail for detail in result["stock_details"].values())


def test_selector_agent_backfills_when_daily_avoidance_drops_below_min(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    primary_codes = [f"C{i}" for i in range(target_min)]
    backup_codes = [f"D{i}" for i in range(5)]
    _write_layer3_fixture(
        tmp_path, monkeypatch, selected_codes=primary_codes, stage2_codes=primary_codes + backup_codes
    )

    # C0 今天超買，該被踢掉；備援池D0-D4都正常，應該遞補1檔湊回target_min
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in primary_codes}
    market_data["C0"] = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    for code in backup_codes:
        market_data[code] = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)

    state = {"market_data": market_data, "decision_sources": {}}
    result = SelectorAgent().run(state)

    assert "C0" not in result["selected_stocks"]
    assert len(result["selected_stocks"]) == target_min
    assert "D0" in result["selected_stocks"]  # 排序最前的備援股被遞補進來
    assert "本日候補遞補" in result["stock_details"]["D0"]["reason"]


def test_selector_agent_backfills_from_full_stage2_pool_including_former_crowded_stocks(
    tmp_path, monkeypatch
):
    """2026-09-25之後，Active Share預防性排除已拔掉，候補池不再有任何代碼被
    排除在外——以前這裡會被擋下來的股票（例如2330這種共識股），現在應該可以
    正常被候補進來，Active Share風險改由Compliance/Allocator事後精確處理。
    """

    target_min = settings.SELECTOR_TARGET_MIN
    primary_codes = [f"C{i}" for i in range(target_min)]
    _write_layer3_fixture(
        tmp_path, monkeypatch, selected_codes=primary_codes, stage2_codes=primary_codes + ["2330"]
    )

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in primary_codes}
    market_data["C0"] = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    market_data["2330"] = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)

    state = {"market_data": market_data, "decision_sources": {}}
    result = SelectorAgent().run(state)

    assert "2330" in result["selected_stocks"]
    assert len(result["selected_stocks"]) == target_min


# --- 半導體risk-off防禦換股（2026-10-04新增，見agents/selector.py模組說明）---


def test_apply_semiconductor_risk_off_swap_replaces_weakest_semiconductor_first():
    selected = ["2330", "3034", "2881"]
    candidate_pool = [
        {"code": "2330", "name": "台積電", "sector": "半導體業"},
        {"code": "3034", "name": "聯詠", "sector": "半導體業"},
        {"code": "2881", "name": "富邦金", "sector": "金融保險"},
    ]
    # stage2排序由好到壞：2330最好，2881中間，3034最差——3034該最先被換出
    stage2_ranked_codes = ["2330", "2881", "3034"]

    result = apply_semiconductor_risk_off_swap(selected, candidate_pool, stage2_ranked_codes)

    assert "3034" in result["swapped_out"]
    assert "2330" in result["swapped_out"]  # 兩檔半導體都被換掉（缺3檔電信，但只有2檔半導體可換）
    assert set(result["swapped_in"]) == {"2412", "3045"}
    assert result["swapped_out"].index("3034") < result["swapped_out"].index("2330")  # 最弱的先換
    assert "2881" in result["selected"]  # 非半導體持股不受影響
    assert len(result["selected"]) == len(selected)  # 總檔數不變


def test_apply_semiconductor_risk_off_swap_noop_when_telecom_already_selected():
    selected = ["2412", "3045", "4904", "2881"]
    candidate_pool = [{"code": "2881", "name": "富邦金", "sector": "金融保險"}]

    result = apply_semiconductor_risk_off_swap(selected, candidate_pool, selected)

    assert result == {"selected": selected, "swapped_out": [], "swapped_in": []}


def test_apply_semiconductor_risk_off_swap_stops_when_no_semiconductor_to_remove():
    """選股清單裡沒有半導體持股可以換時，電信三雄不會被硬塞進去撐爆檔數。"""

    selected = ["2881", "2887"]
    candidate_pool = [
        {"code": "2881", "name": "富邦金", "sector": "金融保險"},
        {"code": "2887", "name": "台新金", "sector": "金融保險"},
    ]

    result = apply_semiconductor_risk_off_swap(selected, candidate_pool, selected)

    assert result == {"selected": selected, "swapped_out": [], "swapped_in": []}


def test_selector_agent_applies_risk_off_swap_when_active(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    generic_codes = [f"C{i}" for i in range(target_min - 1)]
    primary_codes = generic_codes + ["2330"]  # 2330是半導體，排在stage2排序最後（最弱）
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=primary_codes, stage2_codes=primary_codes)

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in primary_codes}
    candidate_pool = [{"code": "2330", "name": "台積電", "sector": "半導體業"}]

    state = {
        "market_data": market_data,
        "decision_sources": {},
        "candidate_pool": candidate_pool,
        "semiconductor_risk_off": {"active": True},
    }
    result = SelectorAgent().run(state)

    assert "2330" not in result["selected_stocks"]
    assert "2412" in result["selected_stocks"]
    assert len(result["selected_stocks"]) == target_min
    assert "半導體risk-off防禦換股" in result["stock_details"]["2412"]["reason"]
    assert "半導體risk-off防禦換股" in result["selection_summary"]


def test_selector_agent_skips_risk_off_swap_when_inactive(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    generic_codes = [f"C{i}" for i in range(target_min - 1)]
    primary_codes = generic_codes + ["2330"]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=primary_codes, stage2_codes=primary_codes)

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in primary_codes}

    state = {"market_data": market_data, "decision_sources": {}}
    result = SelectorAgent().run(state)

    assert "2330" in result["selected_stocks"]
    assert result["selected_stocks"] == primary_codes


# SEL-15: ★ 候補名單：Stage2 排在最終名單後面的下幾名；Layer3 名單裡被安全閥擋掉的不能當候補，
# 候補自己也要過安全閥，檔數照 SELECTOR_BENCH_SIZE
def test_sel15_bench_skips_layer3_excluded_and_applies_avoidance(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "SELECTOR_BENCH_SIZE", 2)
    primary_codes = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN + 1)]
    _write_layer3_fixture(
        tmp_path, monkeypatch, selected_codes=primary_codes, stage2_codes=primary_codes + ["B0", "B1", "B2", "B3"]
    )
    normal = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)
    overbought = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    market_data = {code: normal for code in primary_codes + ["B0", "B2", "B3"]}
    market_data["C0"] = overbought  # 主名單被安全閥擋掉
    market_data["B1"] = overbought  # 候補也要過安全閥

    result = SelectorAgent().run({"market_data": market_data, "decision_sources": {}})

    assert "C0" not in result["selected_stocks"]
    assert result["bench_stocks"] == ["B0", "B2"]  # C0 不回來當候補、B1 超買跳過、只取 2 檔
    assert "候補" in result["stock_details"]["B0"]["reason"]


def _bullish(**overrides) -> dict:
    """多頭排列（close > MA20 > MA60）、沒超買、沒重挫的指標。"""

    return make_indicators(**{"close": 110, "ma20": 105, "ma60": 100, "k": 60, "d": 50, **overrides})


# SEL-16: ★ 大跌日 Stage2 用完仍不足：從官方名單挑「過安全閥＋多頭排列」的，依動能分數高到低補
def test_sel16_universe_backfill_picks_bullish_by_score():
    market_data = {
        "U1": _bullish(),  # 多頭、分數高
        "U2": make_indicators(close=103, ma20=102, ma60=100, k=50, d=50),  # 多頭、分數低
        "U3": make_indicators(close=95, ma20=100, ma60=105, k=50, d=50),  # 空頭排列 → 不補
        "U4": _bullish(recent_3day_change_pct=-0.06),  # 安全閥擋掉 → 不補
        "X1": _bullish(),  # 今天已被安全閥排除的代碼 → 不補
    }

    result = backfill_from_official_universe(
        ["S1"], ["S1", "U2", "U1", "U3", "U4", "X1", "NODATA"], {"X1"}, market_data, target_min=3
    )

    assert result["selected"] == ["S1", "U1", "U2"]
    assert result["backfilled"] == ["U1", "U2"]


# SEL-17: 已達下限就不補（平常日行為不變）
def test_sel17_universe_backfill_noop_when_target_met():
    result = backfill_from_official_universe(["S1", "S2"], ["U1"], set(), {"U1": _bullish()}, target_min=2)

    assert result == {"selected": ["S1", "S2"], "backfilled": []}


# SEL-18: 官方名單合格股不夠時，補多少算多少，不報錯
def test_sel18_universe_backfill_partial_when_pool_short():
    result = backfill_from_official_universe(["S1"], ["U1"], set(), {"U1": _bullish()}, target_min=5)

    assert result["selected"] == ["S1", "U1"]


# SEL-19: ★ Agent 串接：Layer3＋Stage2 全被安全閥擋，從官方名單補足 target_min，理由標「官方名單遞補」
def test_sel19_agent_backfills_from_official_universe(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    crashed = [f"C{i}" for i in range(target_min)]
    universe = [f"U{i}" for i in range(target_min)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=crashed, stage2_codes=crashed)
    market_data = {code: _bullish(recent_3day_change_pct=-0.08) for code in crashed}
    market_data.update({code: _bullish() for code in universe})

    result = SelectorAgent().run({
        "market_data": market_data,
        "decision_sources": {},
        "candidate_pool": [{"code": code, "sector": "金融保險"} for code in crashed + universe],
    })

    assert len(result["selected_stocks"]) == target_min
    assert not set(result["selected_stocks"]) & set(crashed)
    assert result["stock_details"]["U0"]["reason"].startswith("【本日官方名單遞補】")
    assert "官方名單遞補" in result["selection_summary"]


# SEL-20: ★ 半導體防禦期間，官方名單續補排在換股之後：電信股不能先被續補進來，害半導體沒被換掉
def test_sel20_universe_backfill_runs_after_risk_off_swap(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    layer3 = ["2330"] + [f"C{i}" for i in range(target_min - 1)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=layer3, stage2_codes=layer3)
    telecom = list(settings.TELECOM_DEFENSIVE_WHITELIST)
    market_data = {code: _bullish(recent_3day_change_pct=-0.08) for code in layer3[1:]}
    market_data["2330"] = _bullish()
    market_data.update({code: _bullish(k=80) for code in telecom})  # 分數最高，續補會先挑
    market_data.update({code: _bullish() for code in ["U0", "U1"]})
    candidate_pool = [{"code": code, "sector": "其他"} for code in layer3[1:] + telecom + ["U0", "U1"]]

    result = SelectorAgent().run({
        "market_data": market_data,
        "decision_sources": {},
        "candidate_pool": candidate_pool + [{"code": "2330", "sector": settings.SEMICONDUCTOR_SECTOR_NAME}],
        "semiconductor_risk_off": {"active": True},
    })

    assert "2330" not in result["selected_stocks"]
    assert "半導體risk-off防禦換股" in result["selection_summary"]


# SEL-21: ★ 半導體防禦期間，官方名單續補跳過半導體（防禦期不加碼半導體，補進來也配不到錢）
def test_sel21_universe_backfill_skips_semiconductor_during_risk_off(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    crashed = [f"C{i}" for i in range(target_min)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=crashed, stage2_codes=crashed)
    market_data = {code: _bullish(recent_3day_change_pct=-0.08) for code in crashed}
    market_data.update({"S0": _bullish(k=80), "F0": _bullish()})
    candidate_pool = [{"code": code, "sector": "其他"} for code in crashed + ["F0"]]
    candidate_pool.append({"code": "S0", "sector": settings.SEMICONDUCTOR_SECTOR_NAME})

    result = SelectorAgent().run({
        "market_data": market_data,
        "decision_sources": {},
        "candidate_pool": candidate_pool,
        "semiconductor_risk_off": {"active": True},
    })

    assert "S0" not in result["selected_stocks"]
    assert "F0" in result["selected_stocks"]


# SEL-22: ★ 大跌日 3 日跌 8%：未達大跌日門檻，不排除
def test_sel22_large_decline_day_keeps_eight_percent_drop():
    indicators = _bullish(recent_3day_change_pct=-0.08)

    excluded, _ = is_excluded_by_avoidance_rules(indicators, is_large_decline_day=True)

    assert excluded is False


# SEL-23: 大跌日 3 日跌剛好 10%：仍排除（<= 判斷），理由要寫出大跌日門檻
def test_sel23_large_decline_day_excludes_exactly_ten_percent_drop():
    indicators = _bullish(recent_3day_change_pct=-0.10)

    excluded, reason = is_excluded_by_avoidance_rules(indicators, is_large_decline_day=True)

    assert excluded is True
    assert "10%" in reason


# SEL-24: 大跌日只放寬跌幅門檻，K 值超買照樣排除
def test_sel24_large_decline_day_still_excludes_overbought():
    indicators = _bullish(k=95, k_90_percentile=90)

    excluded, reason = is_excluded_by_avoidance_rules(indicators, is_large_decline_day=True)

    assert excluded is True
    assert "超買" in reason


# SEL-25: ★ Agent 串接：大跌日名單與候補名單都用放寬門檻，跌超過 10% 的仍擋
def test_sel25_agent_applies_large_decline_threshold_to_list_and_bench(tmp_path, monkeypatch):
    layer3 = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=layer3, stage2_codes=layer3 + ["B0", "B1"])
    market_data = {code: _bullish(recent_3day_change_pct=-0.08) for code in layer3 + ["B0"]}
    market_data["B1"] = _bullish(recent_3day_change_pct=-0.12)

    result = SelectorAgent().run({
        "market_data": market_data,
        "decision_sources": {},
        "market_condition": {"is_large_decline": True},
    })

    assert result["selected_stocks"] == layer3
    assert result["bench_stocks"] == ["B0"]


# SEL-26: ★ Agent 串接：大跌日 Stage2 候補與官方名單續補也用放寬門檻
def test_sel26_agent_applies_large_decline_threshold_to_backfills(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    layer3 = [f"C{i}" for i in range(target_min - 2)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=layer3, stage2_codes=layer3 + ["B0"])
    market_data = {code: _bullish() for code in layer3}
    market_data.update({code: _bullish(recent_3day_change_pct=-0.08) for code in ["B0", "U0"]})

    result = SelectorAgent().run({
        "market_data": market_data,
        "decision_sources": {},
        "market_condition": {"is_large_decline": True},
        "candidate_pool": [{"code": code, "sector": "其他"} for code in layer3 + ["B0", "U0"]],
    })

    assert result["selected_stocks"] == layer3 + ["B0", "U0"]


# SEL-27: ★ 連續兩天：大跌日放寬，隔天不是大跌日就恢復 -5%，放寬不會延續
def test_sel27_threshold_returns_to_normal_the_day_after_large_decline(tmp_path, monkeypatch):
    layer3 = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=layer3, stage2_codes=layer3)
    market_data = {code: _bullish(recent_3day_change_pct=-0.08) for code in layer3}

    def selected_on(is_large_decline: bool) -> list[str]:
        return SelectorAgent().run({
            "market_data": market_data,
            "decision_sources": {},
            "market_condition": {"is_large_decline": is_large_decline},
        })["selected_stocks"]

    assert selected_on(True) == layer3
    assert selected_on(False) == []


# SEL-28: ★ 重選補缺額（大跌日硬停損後檔數不足）：多頭排列的先補；不夠再放寬到「月線 > 季線」（今天跌破月線、
# 中期趨勢仍向上）；上一輪判賣出的、空頭排列的不補
def test_sel28_reselection_relaxes_trend_gate_to_ma20_above_ma60():
    from agents.selector import _backfill_from_universe_after_swap

    selected = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN)]
    market_data = {
        "B0": _bullish(),  # 多頭排列 → 先補
        "M1": make_indicators(close=95, ma20=104, ma60=100, k=60, d=50),  # 月線 > 季線、分數高
        "M2": make_indicators(close=95, ma20=101, ma60=100, k=50, d=50),  # 月線 > 季線、分數低
        "SOLD": make_indicators(close=95, ma20=110, ma60=100, k=70, d=50),  # 上一輪硬停損賣出
        "DOWN": make_indicators(close=95, ma20=98, ma60=100, k=60, d=50),  # 月線 < 季線 → 不補
    }
    state = {
        "candidate_pool": [{"code": code, "sector": "其他"} for code in market_data],
        "market_data": market_data,
        "market_condition": {"is_large_decline": True},
        "signal_analysis": {"SOLD": {"action": "SELL"}},
        "stock_count_shortfall": 3,
    }

    result = _backfill_from_universe_after_swap(selected, {}, [], state)

    assert result["backfilled"] == ["B0", "M1", "M2"]


# SEL-29: 平常（沒有缺額）的官方名單續補仍只補多頭排列，行為不變
def test_sel29_universe_backfill_without_shortfall_keeps_bullish_gate():
    from agents.selector import _backfill_from_universe_after_swap

    selected = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN - 2)]
    market_data = {
        "B0": _bullish(),
        "M1": make_indicators(close=95, ma20=104, ma60=100, k=60, d=50),
    }
    state = {
        "candidate_pool": [{"code": code, "sector": "其他"} for code in market_data],
        "market_data": market_data,
        "market_condition": {"is_large_decline": True},
    }

    result = _backfill_from_universe_after_swap(selected, {}, [], state)

    assert result["backfilled"] == ["B0"]
