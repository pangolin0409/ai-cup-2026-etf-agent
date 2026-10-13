"""utils/dplan_writer.py 的測試：D-Plan JSON 產生器（P0 新增，還沒有獨立的
prose 案例書，先直接寫成 pytest，日後要補書再回頭對照）。

重點測三件事：(1) 從 final_state 組出來的 D-Plan 引用鏈是完整、可驗證的，
(2) validate_dplan() 真的抓得到指南裡明講會被拒收的問題（孤兒引用、超賣、
持股覆蓋不完整），(3) market_view.posture 是從實際交易結果反推，不是憑空編的。
"""

import json

from conftest import make_indicators

from config import settings
from utils.dplan_writer import (
    DPlanValidationError,
    build_dplan,
    classify_decision_action,
    determine_net_exposure_intent,
    validate_dplan,
    write_dplan,
    ADD, BUY, SELL_ALL, TRIM,
)


def _indicators(code, price=100.0):
    return make_indicators(
        close=price, ma20=price, ma60=price, k=60, d=50, average_price=price, order_sizing_close=price
    )


def _final_state():
    """1101(A)：新買進（BUY）。1102(B)：股數不變（no_trade）。1103(C)：全部出清（SELL_ALL），
    刻意不給 stock_details，模擬「既有持股但今天不在候選池評分內」的孤兒持股。
    """

    market_data = {"1101": _indicators("1101", 100.0), "1102": _indicators("1102", 50.0), "1103": _indicators("1103", 30.0)}
    stock_details = {
        "1101": {
            "ma20_ma60_ratio": 1.0,
            "k_value": 60,
            "d_value": 50,
            "score": 5.0,
            "signal_strength": "strong",
            "sector": "半導體",
            "reason": "6年報酬率高，技術面強勢",
            "crowdedness": {"etf_count": 1, "etf_ratio": 0.1, "average_weight": 0.02, "is_crowded": False},
            "historical_return": {"return_pct": 30.0, "trades": 20},
            "credibility_weighted_return": 30.0,
        },
        "1102": {
            "ma20_ma60_ratio": 1.0,
            "k_value": 55,
            "d_value": 50,
            "score": 2.0,
            "signal_strength": "medium",
            "sector": "金融",
            "reason": "報酬中等，維持觀望",
            "crowdedness": {"etf_count": 0, "etf_ratio": 0.0, "average_weight": 0.0, "is_crowded": False},
            "historical_return": {"return_pct": 10.0, "trades": 15},
            "credibility_weighted_return": 7.5,
        },
        # "1103" 故意不放：模擬孤兒持股（今天不在候選池評分內）
    }
    signal_analysis = {
        "1101": {"action": "BUY", "confidence": 0.8, "reasoning": "MA金叉且K>D，訊號轉強"},
        "1102": {"action": "HOLD", "confidence": 0.6, "reasoning": "訊號中性，維持觀望"},
        "1103": {
            "action": "SELL",
            "confidence": 0.9,
            "reasoning": "硬停損強制執行，損益 -7.5%",
            "position_action": {"sell_amount": 1.0, "hold_amount": 0.0},
        },
    }
    current_holdings = {
        "1102": {"shares": 2000, "avg_cost": 45.0, "holding_days": 5},
        "1103": {"shares": 3000, "avg_cost": 35.0, "holding_days": 10},
    }
    allocation_plan = {
        "1101": {
            "final_allocation": 0.10,
            "target_shares": 1000,
            "current_holding": 0,
            "shares_to_trade": 1000,
            "trade_action": "BUY",
            "trade_cost": 100_000.0,
            "transaction_fee": 142.5,
            "reasoning": "6年報酬率高，技術面強勢",
        },
        "1102": {
            "final_allocation": 0.05,
            "target_shares": 2000,
            "current_holding": 2000,
            "shares_to_trade": 0,
            "trade_action": "HOLD",
            "trade_cost": 0.0,
            "transaction_fee": 0.0,
            "reasoning": "報酬中等，維持觀望",
        },
        "1103": {
            "final_allocation": 0.0,
            "target_shares": 0,
            "current_holding": 3000,
            "shares_to_trade": -3000,
            "trade_action": "SELL",
            "trade_cost": 90_000.0,
            "transaction_fee": 400.0,
            "reasoning": "硬停損強制執行",
        },
    }
    # validate_dplan() 現在會獨立覆核持股檔數（20-30檔）跟現金比例（<25%）——
    # A/B/C 三檔不夠撐過這兩個檢查，補 18 檔沒有交易動作的填充持股（2001~2018，官方 schema 要求 ticker 是 4 位數字），
    # 湊到 20 檔、現金比例壓到合規範圍，才不會讓其他只在意 A/B/C 行為的測試
    # 意外被新加的獨立覆核擋下來。
    filler_codes = [f"{2000 + i}" for i in range(1, 19)]
    for code in filler_codes:
        market_data[code] = _indicators(code, 20.0)
        current_holdings[code] = {"shares": 500, "avg_cost": 18.0, "holding_days": 3}
        allocation_plan[code] = {
            "final_allocation": 0.005,
            "target_shares": 500,
            "current_holding": 500,
            "shares_to_trade": 0,
            "trade_action": "HOLD",
            "trade_cost": 0.0,
            "transaction_fee": 0.0,
            "reasoning": "填充持股，維持不動",
        }

    allocation_summary = {
        "total_stocks": 2 + len(filler_codes),
        "total_final_allocation": 0.15 + 0.005 * len(filler_codes),
        "total_buy_cost": 100_000.0,
        "total_sell_proceeds": 90_000.0,
        "total_transaction_fees": 542.5,
        "final_cash": 800_000.0,
        "cash_ratio": 0.15,
    }

    return {
        "date": "2026-09-18",
        "market_data": market_data,
        "market_condition": {"index_change_pct": 0.005, "is_large_decline": False, "volatility_level": "NORMAL"},
        "stock_details": stock_details,
        "signal_analysis": signal_analysis,
        "current_holdings": current_holdings,
        "allocation_plan": allocation_plan,
        "allocation_summary": allocation_summary,
        "account_value": 1_000_000.0,
    }


# DPLAN-01: 從 final_state 組出的 D-Plan，引用鏈完整，驗證不該報錯
def test_dplan01_build_and_validate_happy_path():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])  # 不該拋例外

    assert dplan["team_id"] == "TEAM_TEST"
    assert dplan["trade_date"] == "2026-09-18"
    assert len(dplan["sources"]) == 5
    assert {s["source_id"] for s in dplan["sources"]} == {"S1", "S2", "S3", "S4", "S5"}


# DPLAN-02: 沒有 stock_details 的孤兒持股（C），觀察只能引用 S2，不能假裝有候選池評分依據
def test_dplan02_orphan_holding_gets_fallback_observation_source():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    c_observation = next(o for o in dplan["observations"] if o["statement"].startswith("1103："))
    assert c_observation["source_ref"] == ["S2"]

    a_observation = next(o for o in dplan["observations"] if o["statement"].startswith("1101："))
    assert set(a_observation["source_ref"]) == {"S2", "S3", "S4"}


# DPLAN-03: 每檔目前持股（B、C）都要出現在 decisions 或 no_trade_decisions 恰好一次
def test_dplan03_every_current_holding_covered_exactly_once():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    decision_tickers = [d["ticker"] for d in dplan["decisions"]]
    no_trade_tickers = [n["ticker"] for n in dplan["no_trade_decisions"]]

    assert "1102" in no_trade_tickers and "1102" not in decision_tickers  # 股數沒變 -> no_trade
    assert "1103" in decision_tickers and "1103" not in no_trade_tickers  # 全部出清 -> decisions
    assert "1101" in decision_tickers  # 新買進 -> decisions


# DPLAN-04: 新買進、全部出清的 decision action 判斷正確
def test_dplan04_decision_actions_classified_correctly():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    by_ticker = {d["ticker"]: d for d in dplan["decisions"]}
    assert by_ticker["1101"]["action"] == BUY
    assert by_ticker["1103"]["action"] == SELL_ALL


# DPLAN-05: ★ 引用不存在的節點，validate_dplan 要抓出來（防反例 TEAM_043 那種孤兒引用）
def test_dplan05_broken_reference_is_rejected():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    dplan["inferences"][0]["premise_refs"].append("O999")  # 引用不存在的 observation

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "O999" in str(exc)


# DPLAN-06: ★ 超賣（委託賣出股數超過實際持有股數）要被擋下，不能讓 C13 拒收的檔案生出來
def test_dplan06_oversell_is_rejected():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    c_order = next(o for o in dplan["orders"] if o["ticker"] == "1103")
    c_order["shares"] = 99_000  # C 只有 3000 股，這裡故意超賣

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "超賣" in str(exc)


# DPLAN-07: 持股覆蓋不完整（少了一檔目前持股）要被擋下
def test_dplan07_missing_holding_coverage_is_rejected():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    dplan["no_trade_decisions"] = [n for n in dplan["no_trade_decisions"] if n["ticker"] != "1102"]

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "1102" in str(exc)


# DPLAN-15: ★ 獨立覆核——現金比例超過官方25%上限要被擋下，即使上游 Compliance
# Checker 已經因為重試用完降級成 FAIL_BUT_PROCEED 放行了，這裡也要再抓一次
# （這正是這項檢查存在的理由：不能因為上游「處理過」就假設沒事）。
def test_dplan15_independent_recheck_rejects_cash_over_ceiling():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    over_ceiling_summary = dict(state["allocation_summary"], cash_ratio=0.30)

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], over_ceiling_summary)
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "現金比例" in str(exc)


# DPLAN-16: ★ 獨立覆核——持股檔數不在 20-30 檔範圍要被擋下
def test_dplan16_independent_recheck_rejects_stock_count_out_of_range():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    # 拔掉大部分填充持股，讓持股檔數跌到 20 檔以下
    too_few = dict(list(state["allocation_plan"].items())[:5])

    try:
        validate_dplan(dplan, state["current_holdings"], too_few, state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "持股檔數" in str(exc)


# DPLAN-17: ★ 獨立覆核——單股配置超過上限（台積電25%、其他10%）要被擋下
def test_dplan17_independent_recheck_rejects_single_stock_over_limit():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    over_limit_plan = dict(state["allocation_plan"])
    over_limit_plan["1101"] = dict(over_limit_plan["1101"], final_allocation=0.30)  # 超過其他股票10%上限

    try:
        validate_dplan(dplan, state["current_holdings"], over_limit_plan, state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "單股配置" in str(exc)


# DPLAN-08: write_dplan 沒有 team_id 就該拒絕寫檔，不能生出一份 team_id 是空字串的 D-Plan
def test_dplan08_write_dplan_requires_team_id():
    state = _final_state()
    dplan = build_dplan(state, "", "2026-09-18T08:00:00+08:00")

    try:
        write_dplan(dplan)
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError:
        pass


# DPLAN-09: write_dplan 寫到指南規定的檔名（D-Plan_<team_id>_<trade_date>.json）
def test_dplan09_write_dplan_uses_official_filename_convention(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "REPORTS_DIR", tmp_path)
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    path = write_dplan(dplan)
    assert path.name == "D-Plan_TEAM_TEST_2026-09-18.json"
    assert path.exists()
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["team_id"] == "TEAM_TEST"


# DPLAN-10: ★ market_view.posture 要從實際淨買賣方向反推，不是先驗宣告
def test_dplan10_posture_reflects_actual_net_trade_direction():
    net_buy_summary = {"total_buy_cost": 100_000.0, "total_sell_proceeds": 0.0, "cash_ratio": 0.1}
    net_sell_summary = {"total_buy_cost": 0.0, "total_sell_proceeds": 100_000.0, "cash_ratio": 0.3}
    balanced_summary = {"total_buy_cost": 10_000.0, "total_sell_proceeds": 10_000.0, "cash_ratio": 0.15}
    account_value = 1_000_000.0

    assert determine_net_exposure_intent(net_buy_summary, account_value) == "increase"
    assert determine_net_exposure_intent(net_sell_summary, account_value) == "reduce"
    assert determine_net_exposure_intent(balanced_summary, account_value) == "hold"


# DPLAN-11: decision action 分類的邊界案例（加碼/減碼/不動）
def test_dplan11_classify_decision_action_boundaries():
    assert classify_decision_action(current_holding=0, target_shares=1000) == BUY
    assert classify_decision_action(current_holding=1000, target_shares=2000) == ADD
    assert classify_decision_action(current_holding=2000, target_shares=1000) == TRIM
    assert classify_decision_action(current_holding=1000, target_shares=0) == SELL_ALL
    assert classify_decision_action(current_holding=1000, target_shares=1000) is None
    assert classify_decision_action(current_holding=0, target_shares=0) is None


# DPLAN-13: ★ 實測發現的真實 bug——現金比例遠超 25% 官方上限時（多半是合規
# 重試用完降級放行），target_cash_pct_range 的上界如果硬夾在 CASH_RATIO_MAX，
# 會產生「下界 > 上界」的無效區間（2026-09-14 真實跑出 [0.4364, 0.25]）。
def test_dplan13_cash_range_stays_valid_when_actual_cash_exceeds_ceiling():
    from utils.dplan_writer import build_market_view

    over_ceiling_summary = {"total_buy_cost": 0.0, "total_sell_proceeds": 0.0, "cash_ratio": 0.45}
    market_view = build_market_view(
        {"index_change_pct": 0.0, "is_large_decline": False, "volatility_level": "NORMAL"},
        "O1",
        over_ceiling_summary,
        1_000_000.0,
    )
    lo, hi = market_view["posture"]["target_cash_pct_range"]
    assert lo <= hi
    assert "超過官方" in market_view["logic"]


# DPLAN-14: validate_dplan 也要把「下界>上界」這種壞資料擋下來，不能只靠建構端不出錯
def test_dplan14_validator_rejects_invalid_cash_range():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    dplan["market_view"]["posture"]["target_cash_pct_range"] = [0.5, 0.1]

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "target_cash_pct_range" in str(exc)


# DPLAN-12: market_view 的 basis_refs 一定要指向真的存在的大盤 observation
def test_dplan12_market_view_basis_refs_points_to_real_observation():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    obs_ids = {o["obs_id"] for o in dplan["observations"]}
    assert set(dplan["market_view"]["basis_refs"]).issubset(obs_ids)
    assert dplan["market_view"]["regime"] in {"risk_on", "neutral", "risk_off"}


# DPLAN-18: ★ 產出的 D-Plan 要通過主辦方官方 schema v4.3（結構層），版本號填 4.3
def test_dplan18_output_passes_official_schema():
    from utils.dplan_writer import check_official_schema

    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    assert dplan["schema_version"] == "4.3"
    assert check_official_schema(dplan) == []


# DPLAN-19: ★ 時間戳一律 +08:00（帶冒號）；舊版 strftime %z 產生的 +0800 會被 schema 拒收
def test_dplan19_timestamps_use_colon_offset():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    timestamps = [s["content_as_of"] for s in dplan["sources"]] + [s["fetched_at"] for s in dplan["sources"]]
    timestamps.append(dplan["agent_metadata"]["run_completed_at"])
    assert all(ts.endswith("+08:00") for ts in timestamps)


# DPLAN-20: ★ observation.values 只收數字——bool（is_large_decline）、字串（volatility_level）、
# 缺值（None）都不能出現（2026-09-14 真實檔案因此不符 schema）
def test_dplan20_observation_values_are_numbers_only():
    state = _final_state()
    state["market_condition"]["is_large_decline"] = True
    state["market_data"]["1103"]["K"] = None  # 孤兒持股缺 K 值

    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    for observation in dplan["observations"]:
        for value in observation["values"].values():
            assert isinstance(value, (int, float)) and not isinstance(value, bool)
    market_observation = dplan["observations"][0]
    assert "大跌日" in market_observation["statement"]  # 非數字資訊改寫在 statement


# DPLAN-21: ★ 規則版 fallback 的推理文字太短（<20 字）要補上事實出處，不能被 schema 拒收
def test_dplan21_short_inference_logic_padded_to_minimum_length():
    state = _final_state()
    state["stock_details"]["1101"]["reason"] = "K 值超買"
    state["signal_analysis"]["1101"]["reasoning"] = ""

    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    for inference in dplan["inferences"]:
        assert 20 <= len(inference["logic"]) <= 1000


# DPLAN-22: 現金合規但接近上限（24%）時，區間上界加緩衝後不能超過 schema 的 0.25
def test_dplan22_cash_range_capped_at_ceiling_when_compliant():
    from utils.dplan_writer import build_market_view

    near_ceiling_summary = {"total_buy_cost": 0.0, "total_sell_proceeds": 0.0, "cash_ratio": 0.24}
    market_view = build_market_view(
        {"index_change_pct": 0.0, "is_large_decline": False, "volatility_level": "NORMAL"},
        "O1",
        near_ceiling_summary,
        1_000_000.0,
    )
    lo, hi = market_view["posture"]["target_cash_pct_range"]
    assert lo <= hi <= 0.25


# DPLAN-23: ★ 不符官方 schema 的 D-Plan（例如 ticker 不是 4 位數字）validate_dplan 要擋下
def test_dplan23_validator_rejects_schema_violation():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    dplan["orders"][0]["ticker"] = "ABCD"

    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "[schema]" in str(exc)


# DPLAN-24: ★ 前日收盤價（委託股數公式用的價格）要寫進 observation，並引用實際出處：
# 上市→S1（TWSE）、上櫃→S5（TPEx）、交易所查不到退回 yfinance→S2；
# 交易所來源的 content_as_of 是前日（T-1）收盤，不是 T
def test_dplan24_previous_close_cites_exchange_source():
    state = _final_state()
    state["market_data"]["1101"].update(order_sizing_close_source="twse", order_sizing_date="2026-09-17")
    state["market_data"]["1102"].update(order_sizing_close_source="tpex", order_sizing_date="2026-09-17")
    for code, indicators in state["market_data"].items():
        indicators.setdefault("order_sizing_date", "2026-09-17")

    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    observation_by_code = {o["statement"][:4]: o for o in dplan["observations"][1:]}

    assert "S1" in observation_by_code["1101"]["source_ref"]
    assert "S5" in observation_by_code["1102"]["source_ref"]
    assert "S2" in observation_by_code["1103"]["source_ref"]  # 沒標出處＝yfinance
    assert observation_by_code["1101"]["values"]["previous_close"] == 100.0
    source_by_id = {s["source_id"]: s for s in dplan["sources"]}
    assert source_by_id["S1"]["content_as_of"].startswith("2026-09-17")


# DPLAN-25: 來源整理（2026-10-12）：S3 Fundmeow 是彙整網站→vendor；S4 改成 Layer2 多因子評分
# （observation 主要佐證數字的出處）；舊方案A 的 historical_return 不再出現在 D-Plan
def test_dplan25_sources_reorganized():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    source_by_id = {s["source_id"]: s for s in dplan["sources"]}

    assert source_by_id["S3"]["authority"] == "vendor"
    assert source_by_id["S4"]["authority"] == "other"
    assert "Layer2" in source_by_id["S4"]["name"]
    assert source_by_id["S4"]["url"].endswith("stock_selection/layer2_filter.py")
    assert "historical_return" not in json.dumps(dplan, ensure_ascii=False)


def _inference_for(dplan: dict, ticker: str) -> dict:
    """decisions 用 inference_refs、no_trade_decisions 用 reason_refs，兩邊都查。"""

    inference_by_id = {i["inf_id"]: i for i in dplan["inferences"]}
    for decision in dplan["decisions"]:
        if decision["ticker"] == ticker:
            return inference_by_id[decision["inference_refs"][0]]
    no_trade = next(n for n in dplan["no_trade_decisions"] if n["ticker"] == ticker)
    return inference_by_id[no_trade["reason_refs"][0]]


def _risk_off_state(active: bool, cumulative_return_pct: float | None = -4.2):
    state = _final_state()
    state["candidate_pool"] = [
        {"code": "1101", "sector": "半導體業"},
        {"code": "1102", "sector": "金融保險業"},
    ]
    state["semiconductor_risk_off"] = {
        "active": active,
        "sox_cumulative_return_pct": cumulative_return_pct,
        "sox_as_of_date": "2026-09-17" if cumulative_return_pct is not None else None,
        "raw_triggered": active,
    }
    return state


# DPLAN-26: ★ SOX 納入 market_view 依據；防禦模式啟動時，被調降的半導體股推論要引用 SOX，
# 大盤判定不是 risk_off 時把方向相反的 SOX 訊號列進 counter_evidence
def test_dplan26_sox_cited_in_market_view_and_semiconductor_inference():
    from utils.dplan_writer import check_official_schema

    state = _risk_off_state(active=True)
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    sox_source = next(s for s in dplan["sources"] if s["source_id"] == "S6")
    assert sox_source["content_as_of"] == "2026-09-18T05:00:00+08:00"  # 美股 9/17 收盤＝台北 9/18 清晨
    sox_observation = dplan["observations"][1]
    assert sox_observation["source_ref"] == ["S6"]
    assert sox_observation["values"]["sox_cumulative_return_pct"] == -4.2

    market_view = dplan["market_view"]
    assert sox_observation["obs_id"] in market_view["basis_refs"]
    assert market_view["regime"] == "neutral"  # regime 只看 0050，不因 SOX 改判
    assert "半導體防禦模式啟動" in market_view["counter_evidence"]

    semiconductor_inference = _inference_for(dplan, "1101")
    financial_inference = _inference_for(dplan, "1102")
    assert sox_observation["obs_id"] in semiconductor_inference["premise_refs"]
    assert "risk-off" in semiconductor_inference["logic"]
    assert sox_observation["obs_id"] not in financial_inference["premise_refs"]
    assert check_official_schema(dplan) == []


# DPLAN-27: 抓不到 ^SOX 資料時不列 S6、也不列 SOX observation，引用鏈不能留斷點
def test_dplan27_missing_sox_data_omits_source_and_observation():
    state = _risk_off_state(active=False, cumulative_return_pct=None)
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")

    assert [s["source_id"] for s in dplan["sources"]] == ["S1", "S2", "S3", "S4", "S5"]
    assert dplan["market_view"]["basis_refs"] == ["O1"]
    assert dplan["market_view"]["counter_evidence"] is None
    validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])


# DPLAN-28: ★ 宣告權重代入官方公式（指南 §⑥）一定還原出 Allocator 的股數——
# 2026-10-12 練習 D-Plan 30 筆委託有 6 筆差 1 張（4 位小數四捨五入、共用資金池至少 1 張）
def test_dplan28_declared_weight_reproduces_shares_via_official_formula():
    import random

    from utils.dplan_writer import declare_target_weight, official_target_shares

    rng = random.Random(20261013)
    for _ in range(2000):
        nav = rng.uniform(5e8, 2e9)
        close = rng.choice([rng.uniform(10, 100), rng.uniform(100, 3000), rng.uniform(3000, 20000)])
        target_shares = rng.randint(1, 2000) * 1000
        weight = declare_target_weight("1101", target_shares, nav, close)
        assert official_target_shares(weight, nav, close) == target_shares
    assert declare_target_weight("1101", 0, 1e9, 100.0) == 0.0


# DPLAN-29: 中點（+半張）超過單股 10% 上限時，宣告值退到區間下緣，不讓 D-Plan 看起來超限
def test_dplan29_declared_weight_stays_within_limit_when_possible():
    from utils.dplan_writer import declare_target_weight, official_target_shares

    nav, close = 1_000_000_000.0, 9_990.0
    target_shares = 10_000  # 實際 9.99%，中點（10.5 張）10.49% 會超過上限，要退到區間下緣
    weight = declare_target_weight("1101", target_shares, nav, close)
    assert weight <= 0.10
    assert official_target_shares(weight, nav, close) == target_shares


# DPLAN-30: ★ validate_dplan 用官方公式逐筆核對委託，委託股數被改過就擋下
def test_dplan30_validator_rejects_order_not_matching_official_formula():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    kwargs = {"market_data": state["market_data"], "account_value": state["account_value"]}
    validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"], **kwargs)

    buy_order = next(o for o in dplan["orders"] if o["side"] == "BUY")
    buy_order["shares"] += 1000
    try:
        validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"], **kwargs)
        assert False, "應該要拋出 DPlanValidationError"
    except DPlanValidationError as exc:
        assert "官方公式" in str(exc)
