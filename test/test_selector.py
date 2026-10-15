"""對應 docs/archive/test_cases/01_selector.txt 的測試案例（SEL-01 ~ SEL-09，通用工具函數部分）。

SEL-10 ~ SEL-14（classify_signal_strength、select_stocks_by_rules，舊版
MA/KD+歷史報酬選股策略）已隨該策略一起封存，見
agents/_archive/test_selector_old_ma_kd_strategy.py。2026-09-24 之後新增的
Selector 每日流程（Layer3輸出讀取、當日安全閥、候補遞補）測試，接在本檔
SEL-09 後面，不佔用 SEL 編號（不屬於原始 01_selector.txt 規格書涵蓋範圍）。
"""

import csv
import json

from conftest import make_indicators

from config import settings
from agents.selector import (
    SelectorAgent,
    apply_daily_avoidance_check,
    apply_semiconductor_risk_off_swap,
    backfill_from_stage2_ranking,
    build_layer2_only_backfill_ranking,
    build_layer2_only_selection,
    calculate_crowdedness,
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


# --- 軌道二B組（2026-09-29新增）：跳過Layer3，只用Layer2排序 ---


def _write_layer2_candidates_fixture(tmp_path, monkeypatch, ranked_codes: list[str]) -> None:
    path = tmp_path / "layer2_candidates.csv"
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=["rank", "code"])
        writer.writeheader()
        for i, code in enumerate(ranked_codes, start=1):
            writer.writerow({"rank": i, "code": code})
    monkeypatch.setattr(settings, "LAYER2_CANDIDATES_PATH", path)


def test_build_layer2_only_selection_takes_top_n_by_rank(tmp_path, monkeypatch):
    ranked_codes = [f"C{i}" for i in range(40)]
    _write_layer2_candidates_fixture(tmp_path, monkeypatch, ranked_codes)

    result = build_layer2_only_selection()
    assert result["selected_codes"] == ranked_codes[: settings.SELECTOR_TARGET_MAX]


def test_build_layer2_only_backfill_ranking_returns_full_ranked_list(tmp_path, monkeypatch):
    ranked_codes = [f"C{i}" for i in range(40)]
    _write_layer2_candidates_fixture(tmp_path, monkeypatch, ranked_codes)

    assert build_layer2_only_backfill_ranking() == ranked_codes


def test_selector_agent_injected_layer2_only_loaders_skip_layer3_entirely(tmp_path, monkeypatch):
    """B組用注入的loader時，完全不該碰Layer3的檔案——把Layer3路徑指到不存在
    的檔案，驗證SelectorAgent還是能正常跑完（沒有嘗試讀取它）。
    """

    target_min = settings.SELECTOR_TARGET_MIN
    ranked_codes = [f"C{i}" for i in range(40)]
    _write_layer2_candidates_fixture(tmp_path, monkeypatch, ranked_codes)
    monkeypatch.setattr(settings, "LAYER3_FINAL_SELECTION_PATH", tmp_path / "does_not_exist.json")
    monkeypatch.setattr(settings, "LAYER3_STAGE2_RESULT_PATH", tmp_path / "also_does_not_exist.json")

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in ranked_codes}
    state = {"market_data": market_data, "decision_sources": {}}

    agent = SelectorAgent(
        selection_loader=build_layer2_only_selection,
        backfill_ranking_loader=build_layer2_only_backfill_ranking,
    )
    result = agent.run(state)

    assert result["selected_stocks"] == ranked_codes[: settings.SELECTOR_TARGET_MAX]
    assert result["decision_sources"]["selector"] == "deterministic_layer2_only"
    assert len(result["selected_stocks"]) >= target_min


def test_selector_agent_layer2_only_backfills_from_layer2_ranking_not_layer3(tmp_path, monkeypatch):
    """B組跌破下限時要從Layer2的完整排序遞補，不是Layer3 Stage2排序。"""

    target_min = settings.SELECTOR_TARGET_MIN
    ranked_codes = [f"C{i}" for i in range(target_min)] + [f"D{i}" for i in range(5)]
    _write_layer2_candidates_fixture(tmp_path, monkeypatch, ranked_codes)
    monkeypatch.setattr(settings, "SELECTOR_TARGET_MAX", target_min)  # 讓主名單剛好等於下限，方便測試遞補
    monkeypatch.setattr(settings, "LAYER3_STAGE2_RESULT_PATH", tmp_path / "does_not_exist.json")

    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in ranked_codes}
    market_data["C0"] = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)  # 超買踢掉

    state = {"market_data": market_data, "decision_sources": {}}
    agent = SelectorAgent(
        selection_loader=build_layer2_only_selection,
        backfill_ranking_loader=build_layer2_only_backfill_ranking,
    )
    result = agent.run(state)

    assert "C0" not in result["selected_stocks"]
    assert "D0" in result["selected_stocks"]  # 從Layer2完整排序遞補進來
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
