"""對應 docs/archive/test_cases/08_integration.txt 的測試案例（INTG-01 ~ INTG-10）。

這裡不透過完整的 LangGraph（那需要真的連線抓 yfinance/TWSE 資料，太慢也不
穩定），改成把各個機器人的真實函數依照 orchestrator.py 的順序串起來呼叫，
驗證反饋迴圈真的會收斂、不會卡死、也不會漏掉任何一步。
"""

import sys

import pytest

from conftest import make_indicators, StubGeminiClient, with_trade_limits

from config import settings
from agents.allocator import AllocatorAgent
from agents.allocator.orders import build_allocation_plan
from agents.allocator.rules import calculate_base_allocation
from agents.allocator.snapshot import PortfolioSnapshot
from agents.risk_checker import RiskCheckerAgent, ACCEPT as RISK_ACCEPT
from agents.compliance_checker import ComplianceCheckerAgent, PASS, CRITICAL_FAILURE
from agents.strategist import StrategistAgent
from orchestrator import decide_after_risk_check, decide_after_compliance, prepare_reselection_node
from utils.settle.portfolio_writer import compute_next_holdings


def _market_data(codes, price=100.0):
    return {c: make_indicators(close=price, ma20=price, ma60=price, k=50, d=50, average_price=price) for c in codes}


def _candidate_pool(codes, sector="測試"):
    return [{"code": c, "sector": sector} for c in codes]


def _allocator_state(codes, market_data, signals=None, holdings=None, account_value=1_000_000.0, **extra):
    """手組 Allocator 的輸入，補上限制帳；預設全部 BUY、空手、一半產業分散。"""

    holdings = holdings or {}
    invested = sum(h["shares"] * market_data[c]["order_sizing_close"] for c, h in holdings.items())
    state = {
        "signal_analysis": signals or {c: {"action": "BUY", "confidence": 0.8, "position_action": {}} for c in codes},
        "current_holdings": holdings,
        "market_data": market_data,
        "account_value": account_value,
        "current_cash": account_value - invested,
        "stock_details": {},
        "candidate_pool": [{"code": c, "sector": f"產業{i % 8}"} for i, c in enumerate(codes)],
        "semiconductor_risk_off": {"active": False},
        **extra,
    }
    return with_trade_limits(state)


# INTG-01: 風險太高 -> 退回重新配置 -> 再檢查一次通過
def test_intg01_risk_feedback_loop_resolves():
    codes = [f"c{i}" for i in range(25)]
    market_data = _market_data(codes)
    allocation = {c: 0.035 for c in codes}
    allocation["c0"] = 0.22  # 單股過度集中，觸發風險
    allocation_plan, summary = build_allocation_plan(allocation, PortfolioSnapshot({}, {}, market_data, 1_000_000.0), 1_000_000.0, {})
    state = {
        "allocation_plan": allocation_plan,
        "allocation_summary": summary,
        "market_condition": {"is_large_decline": False, "volatility_level": "NORMAL"},
        "candidate_pool": _candidate_pool(codes),
        "risk_attempt": 0,
        "feedback_history": [],
    }
    first_check = RiskCheckerAgent().run(state)
    assert decide_after_risk_check({"risk_assessment": first_check["risk_assessment"]}) == "FEEDBACK_TO_ALLOCATOR"

    suggested = first_check["risk_assessment"]["suggested_adjustments"]
    allocator_state = _allocator_state(
        codes, market_data, pending_feedback_source="risk", risk_assessment=first_check["risk_assessment"],
        allocation_plan=allocation_plan,
    )
    reallocated = AllocatorAgent(layer2_scores_loader=lambda: {c: 50.0 for c in codes}).run(allocator_state)
    risk_limits = [limit for limit in reallocated["trade_limits"] if limit["kind"] == "risk_feedback"]
    assert {limit["code"] for limit in risk_limits} == set(suggested) - {"cash", "stock_count_adjustment"}
    assert all(limit["by"] == "allocator" for limit in risk_limits)
    allocation_plan2, summary2 = reallocated["allocation_plan"], reallocated["allocation_summary"]
    state["allocation_plan"] = allocation_plan2
    state["allocation_summary"] = summary2
    state["risk_attempt"] = first_check["risk_attempt"]
    second_check = RiskCheckerAgent().run(state)
    assert decide_after_risk_check({"risk_assessment": second_check["risk_assessment"]}) == "PROCEED_TO_COMPLIANCE"


# INTG-02: 風險機器人抓到「現金低於安全水位」-> 正確修正
def test_intg02_risk_checker_low_cash_feedback_resolves():
    # 現金不足只貢獻1分風險分數，不足以單獨觸發REJECT門檻(5分)，這裡額外疊加
    # 單股集中(+2)+產業集中(+2)，讓風險分數真的跨過門檻，才能測到「現金反饋
    # 有沒有真的被套用」這件事，不是只測「分數算對了」（那是 RISK-07 測的）。
    codes = [f"c{i}" for i in range(25)]
    allocation = {c: 0.03 for c in codes}
    allocation["c0"] = 0.22  # 單股過度集中
    allocation_plan = {code: {"final_allocation": ratio, "target_shares": 1000} for code, ratio in allocation.items()}
    cash_ratio = 0.05  # 低於安全水位下限(10%)

    state = {
        "allocation_plan": allocation_plan,
        "allocation_summary": {"cash_ratio": cash_ratio},
        "market_condition": {"is_large_decline": False, "volatility_level": "NORMAL"},
        "candidate_pool": _candidate_pool(codes, sector="金融"),  # 全部同產業，疊加產業集中分數
        "risk_attempt": 0,
        "feedback_history": [],
    }
    check = RiskCheckerAgent().run(state)
    assert check["risk_assessment"]["risk_score"] >= settings.RISK_SCORE_ACCEPT_THRESHOLD
    cash_adjustment = check["risk_assessment"]["suggested_adjustments"].get("cash")
    assert cash_adjustment is not None

    market_data = _market_data(codes, price=1.0)
    allocator_state = _allocator_state(
        codes, market_data, pending_feedback_source="risk", risk_assessment=check["risk_assessment"],
        allocation_plan=allocation_plan,
    )
    summary2 = AllocatorAgent(layer2_scores_loader=lambda: {c: 50.0 for c in codes}).run(allocator_state)["allocation_summary"]
    assert summary2["cash_ratio"] >= cash_adjustment["suggested"] - settings.ROUNDING_TOLERANCE


# INTG-03: ★ 持股全是 HOLD、只占 50%（舊流程現金 50%、要 Compliance 退件）→ 限制帳第一輪就讓 HOLD 加碼，
# 現金直接 < 25%，Compliance 一次 PASS（ADR-0013 不變量 L3）
def test_intg03_held_hold_relaxed_so_cash_passes_compliance_first_time():
    codes = [f"c{i}" for i in range(25)]
    market_data = _market_data(codes, price=10.0)
    holdings = {c: {"shares": 2000, "avg_cost": 10.0, "holding_days": 5} for c in codes}  # 每檔 2%
    signals = {c: {"action": "HOLD", "confidence": 0.7, "position_action": {}} for c in codes}
    state = _allocator_state(codes, market_data, signals=signals, holdings=holdings)

    result = AllocatorAgent(layer2_scores_loader=lambda: {c: 50.0 for c in codes}).run(state)

    assert result["allocation_summary"]["cash_ratio"] < settings.CASH_RATIO_MAX
    assert any(limit["kind"] == "relax" and limit["for_rule"] == "cash_max" for limit in result["trade_limits"])
    compliance = ComplianceCheckerAgent().run({
        "allocation_plan": result["allocation_plan"],
        "allocation_summary": result["allocation_summary"],
        "active_etf_holdings": {},
        "compliance_attempt": 0,
    })
    assert compliance["compliance_check"]["checks"]["cash_ratio"]["status"] == "PASS"


# INTG-04: 現金變成負數 -> 觸發重新選股，不是只退回微調
def test_intg04_negative_cash_triggers_reselection_not_minor_fix():
    codes = [f"c{i}" for i in range(25)]
    allocation_plan = {c: {"final_allocation": 0.035, "target_shares": 1000} for c in codes}
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": _candidate_pool(codes),
        "active_etf_holdings": {},
        "allocation_summary": {"cash_ratio": -0.05},
        "compliance_attempt": 0,
        "selector_attempt": 0,
    }
    check = ComplianceCheckerAgent().run(state)
    assert check["compliance_check"]["compliance_status"] == CRITICAL_FAILURE
    routing_state = {"compliance_check": check["compliance_check"], "selector_attempt": 0}
    assert decide_after_compliance(routing_state) == "RESELECT_STOCKS"


# INTG-05: 重新選股只給一次機會
def test_intg05_reselection_only_happens_once():
    check = {"compliance_status": CRITICAL_FAILURE}
    assert decide_after_compliance({"compliance_check": check, "selector_attempt": 0}) == "RESELECT_STOCKS"
    # prepare_reselection_node 執行完，selector_attempt 會變成 1
    reselection_update = prepare_reselection_node({"selector_attempt": 0, "feedback_history": []})
    assert reselection_update["selector_attempt"] == 1
    # 再次撞到 CRITICAL_FAILURE 時，因為 selector_attempt 已經 >=1，不會再重選
    assert decide_after_compliance({"compliance_check": check, "selector_attempt": 1}) == "PROCEED_TO_META"


# INTG-06: 反饋重試次數上限測試
def test_intg06_retry_budget_is_bounded():
    codes = [f"c{i}" for i in range(25)]
    allocation_plan = {c: {"final_allocation": 0.035, "target_shares": 1000} for c in codes}
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": _candidate_pool(codes),
        "active_etf_holdings": {},
        "allocation_summary": {"cash_ratio": 0.30},  # 持續超標，反饋修不好也沒關係，只測次數上限
        "compliance_attempt": settings.MAX_COMPLIANCE_CHECK_RETRIES,  # 已經到上限
    }
    check = ComplianceCheckerAgent().run(state)
    assert check["compliance_check"]["compliance_status"] == "FAIL_BUT_PROCEED"
    assert decide_after_compliance({"compliance_check": check["compliance_check"], "selector_attempt": 0}) == "PROCEED_TO_META"


# INTG-07: ★ 連續兩個交易日，模擬真實的連續運作情境
def test_intg07_two_consecutive_trading_days():
    # === Day 1：從空手開始 ===
    codes = ["A", "B"]
    market_data_day1 = _market_data(codes, price=100.0)
    allocation_day1 = {"A": 0.40, "B": 0.30}
    allocation_plan_day1, _ = build_allocation_plan(allocation_day1, PortfolioSnapshot({}, {}, market_data_day1, 1_000_000.0), 1_000_000.0, {})
    holdings_after_day1 = compute_next_holdings({}, allocation_plan_day1, market_data_day1, "ACCEPT")
    assert holdings_after_day1["A"]["holding_days"] == 0

    # === Day 2：讀取昨天的持倉，A 出現死叉訊號要賣出 ===
    market_data_day2 = {
        "A": make_indicators(close=90, ma20=90, ma60=100, k=40, d=50, average_price=90),  # 死叉，趨勢反轉
        "B": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100),
    }
    strategist_state = {
        "market_data": market_data_day2,
        "current_holdings": holdings_after_day1,
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": ["A", "B"],
        "decision_sources": {},
    }
    strategist_result = StrategistAgent(gemini_client=StubGeminiClient()).run(strategist_state)
    assert strategist_result["signal_analysis"]["A"]["action"] == "SELL"
    assert "position_action" in strategist_result["signal_analysis"]["A"]  # 不會缺欄位當機

    allocator_state = _allocator_state(
        codes, market_data_day2, signals=strategist_result["signal_analysis"], holdings=holdings_after_day1
    )
    allocation_plan_day2 = AllocatorAgent(layer2_scores_loader=lambda: {"A": 50.0, "B": 50.0}).run(allocator_state)["allocation_plan"]
    assert allocation_plan_day2["A"]["target_shares"] < holdings_after_day1["A"]["shares"]
    holdings_after_day2 = compute_next_holdings(holdings_after_day1, allocation_plan_day2, market_data_day2, "ACCEPT")
    # A 被減碼賣出後，如果還有剩，持有天數要正確遞增成 1
    if "A" in holdings_after_day2:
        assert holdings_after_day2["A"]["holding_days"] == 1


# INTG-08: 孤兒持股從選股到配置全程都要被正確處理
def test_intg08_orphaned_holding_flows_through_to_allocation():
    orphan_indicators = make_indicators(close=100, ma20=100, ma60=100, k=60, d=50)
    state = {
        "market_data": {"ORPHAN": orphan_indicators},
        "current_holdings": {"ORPHAN": {"shares": 1000, "avg_cost": 90.0, "holding_days": 2}},
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": [],  # 今天沒被選中
        "decision_sources": {},
    }
    strategist_result = StrategistAgent(gemini_client=StubGeminiClient()).run(state)
    assert "ORPHAN" in strategist_result["signal_analysis"]

    selected_stocks = list(strategist_result["signal_analysis"].keys())
    weights = {"ORPHAN": 80.0}
    base_allocation = calculate_base_allocation(weights, selected_stocks)
    assert "ORPHAN" in base_allocation  # 進了 Allocator 的計算範圍，沒有憑空消失


def _stub_out_tracker_disk_io(monkeypatch, main_module) -> None:
    """main_module.main() 在 run_pipeline 跑完之後，還會呼叫累積3次警告／Active Share
    連續天數這兩個追蹤器——累積警告的 load/save 真的會讀寫硬碟（見
    utils/rules/warning_tracker.py），pytest 執行環境沒有設定 TEST_MODE=true，會直接寫到
    真實的 data/warning_log.json，汙染真實的比賽追蹤紀錄（記憶庫由 conftest 導到 tmp_path）。這裡測的是 main() 的
    CLI流程本身（週末/休市日擋不擋得住），不是這兩個追蹤器的邏輯（那些已經有
    test_warning_tracker.py / test_active_share_streak.py 專門測），所以直接
    stub掉，不讓它們真的碰硬碟。

    2026-10-07新增：main_module.main() 現在在 run_pipeline 之前還會呼叫
    update_active_etf_holdings()，那支會真的連網打wantgoo.com（見
    update_active_etf_holdings.py）——這裡同樣不是要測那支程式本身（已經是
    獨立模組，之後會有自己的測試），只是測main()的CLI流程，一併stub掉，
    不然pytest會變成要連網才能跑完，而且每次執行都要等30檔ETF的真實請求。
    """

    monkeypatch.setattr(main_module, "load_warning_log", lambda: [])
    monkeypatch.setattr(main_module, "save_warning_log", lambda log: None)
    monkeypatch.setattr(main_module, "update_active_etf_holdings", lambda: None)


# INTG-09: ★ 週末（非交易日）不能悄悄跑出錯誤結果，要直接拒絕執行
def test_intg09_weekend_blocked_without_allow_flag(monkeypatch):
    import main as main_module

    monkeypatch.setattr(sys, "argv", ["main.py", "--mode", "formal", "--date", "2026-09-19"])  # 星期六

    def fail_if_called(*args, **kwargs):
        raise AssertionError("週末不該真的執行 run_pipeline")

    monkeypatch.setattr(main_module, "run_pipeline", fail_if_called)
    exit_code = main_module.main()
    assert exit_code == 1


# INTG-10: 加了允許非交易日執行的參數時，才能真的針對週末跑
def test_intg10_allow_flag_permits_weekend_execution(monkeypatch, tmp_path):
    import main as main_module

    monkeypatch.setattr(sys, "argv", ["main.py", "--mode", "formal", "--date", "2026-09-19", "--allow-non-trading-day"])

    called = {}

    def stub_run_pipeline(date, **kwargs):
        called["date"] = date
        return (
            {
                "final_decision": {"final_decision": {"status": "ACCEPT"}},
                "memory_proposal": {"active_share_streak": {"consecutive_fail_days": 0, "last_date": date}},
            },
            str(tmp_path / "fake_log.json"),
            str(tmp_path / "fake_report.txt"),  # main() 會把跨日追蹤節附加到報告書，放 tmp_path 才不會寫進 repo
            str(tmp_path / "fake_dplan.json"),
        )

    monkeypatch.setattr(main_module, "run_pipeline", stub_run_pipeline)
    _stub_out_tracker_disk_io(monkeypatch, main_module)
    exit_code = main_module.main()
    assert exit_code == 0
    assert called["date"] == "2026-09-19"


# INTG-11: ★ 國定假日休市日（不是週末）也要擋，比賽第一天 2026-10-26 剛好是這種情況
# （臺灣光復節 10/25 週日，補假在週一 10/26，跟 COMPETITION_START 撞期）
def test_intg11_market_holiday_blocked_without_allow_flag(monkeypatch):
    import main as main_module

    monkeypatch.setattr(sys, "argv", ["main.py", "--mode", "formal", "--date", "2026-10-26"])

    def fail_if_called(*args, **kwargs):
        raise AssertionError("休市日不該真的執行 run_pipeline")

    monkeypatch.setattr(main_module, "run_pipeline", fail_if_called)
    exit_code = main_module.main()
    assert exit_code == 1


# INTG-12: 加了允許非交易日執行的參數時，才能真的針對休市日跑
def test_intg12_allow_flag_permits_holiday_execution(monkeypatch, tmp_path):
    import main as main_module

    monkeypatch.setattr(sys, "argv", ["main.py", "--mode", "formal", "--date", "2026-10-26", "--allow-non-trading-day"])

    called = {}

    def stub_run_pipeline(date, **kwargs):
        called["date"] = date
        return (
            {
                "final_decision": {"final_decision": {"status": "ACCEPT"}},
                "memory_proposal": {"active_share_streak": {"consecutive_fail_days": 0, "last_date": date}},
            },
            str(tmp_path / "fake_log.json"),
            str(tmp_path / "fake_report.txt"),  # main() 會把跨日追蹤節附加到報告書，放 tmp_path 才不會寫進 repo
            str(tmp_path / "fake_dplan.json"),
        )

    monkeypatch.setattr(main_module, "run_pipeline", stub_run_pipeline)
    _stub_out_tracker_disk_io(monkeypatch, main_module)
    exit_code = main_module.main()
    assert exit_code == 0
    assert called["date"] == "2026-10-26"


# INTG-13: is_market_holiday()/is_trading_day() 基本判斷
def test_intg13_market_holiday_and_trading_day_helpers():
    from utils.runtime.trading_calendar import is_market_holiday, is_trading_day

    assert is_market_holiday("2026-10-26") is True
    assert is_market_holiday("2026-10-27") is False
    assert is_trading_day("2026-10-26") is False  # 休市日
    assert is_trading_day("2026-09-19") is False  # 週末（星期六）
    assert is_trading_day("2026-09-21") is True  # 正常交易日


# INTG-14：★ 持股缺行情（#29，使用者 2026-10-19 選人工處理）：Strategist 給 HOLD、Allocator 不下單，
# D-Plan 覆蓋檢查不過（不用估計價格硬補），事件檔報 ERROR 通知人工處理
def test_intg14_holding_without_market_data_flows_through_to_dplan():
    from utils.dplan.builder import build_dplan
    from utils.dplan.common import DPlanValidationError
    from utils.dplan.validation import validate_dplan
    from utils.runtime.run_events import ERROR, collect_pipeline_events

    account_value = 1_000_000_000.0
    priced_codes = [f"{2001 + i}" for i in range(20)]
    missing_code = "2099"  # 停牌或資料源失敗，market_data 沒有這檔
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in priced_codes}
    current_holdings = {
        code: {"shares": 400_000, "avg_cost": 100.0, "holding_days": 10} for code in [*priced_codes, missing_code]
    }
    state = {
        "date": "2026-10-28",
        "market_data": market_data,
        "current_holdings": current_holdings,
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0, "volatility_level": "NORMAL"},
        "selected_stocks": priced_codes,
        "decision_sources": {},
        "account_value": account_value,
        "current_cash": account_value - 21 * 400_000 * 100.0,
        "stock_details": {},
        "candidate_pool": [{"code": code, "sector": f"產業{i % 5}"} for i, code in enumerate(priced_codes)],
        "semiconductor_risk_off": {"active": False},
    }

    state.update(StrategistAgent(gemini_client=StubGeminiClient()).run(state))
    missing_signal = state["signal_analysis"][missing_code]
    assert missing_signal["action"] == "HOLD"
    assert missing_signal["market_data_missing"] is True

    state = with_trade_limits(state)
    state.update(AllocatorAgent(layer2_scores_loader=lambda: {code: 50.0 for code in priced_codes}).run(state))
    assert state["allocation_plan"].get(missing_code, {}).get("shares_to_trade", 0) == 0  # 不下單

    dplan = build_dplan(state, "TEAM_TEST", "2026-10-27T20:00:00+08:00")
    with pytest.raises(DPlanValidationError, match=missing_code):
        validate_dplan(
            dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"],
            market_data=state["market_data"], account_value=account_value,
        )

    missing_events = [event for event in collect_pipeline_events(state) if event["code"] == "HOLDING_MARKET_DATA_MISSING"]
    assert len(missing_events) == 1
    assert missing_events[0]["severity"] == ERROR
    assert missing_events[0]["detail"]["codes"] == [missing_code]


# INTG-15：★ 空手第一天（#32 10/21 測試流程發現）：BUY 不足 20 檔 → 限制帳第一輪就為檔數讓步（ADR-0013），
# 只補上游審過的股票。不變量：候選池裡技術面最強、但沒被 Selector 選進來的不會被買；
# 防禦期半導體不補；候補 BUY 排在低信心的主名單 HOLD 前面；補完至少 20 檔有股數
def test_intg15_day_one_stock_count_fill_only_buys_reviewed_stocks():
    account_value = 1_000_000_000.0
    main_buy = [f"{1101 + i}" for i in range(3)]
    main_hold = [f"{1201 + i}" for i in range(23)]
    bench_buy, bench_hold = ["1301", "1302"], ["1303"]
    semi_hold, pool_only = "1299", ["1401", "1402", "1403"]
    selected = main_buy + main_hold + [semi_hold]
    neutral = make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)
    strongest = make_indicators(close=100, ma20=130, ma60=100, k=80, d=40)
    market_data = {code: neutral for code in selected + bench_buy + bench_hold}
    market_data.update({code: strongest for code in pool_only})
    signals = {code: {"action": "BUY", "confidence": 0.8} for code in main_buy + bench_buy}
    signals.update({code: {"action": "HOLD", "confidence": 0.70 - i * 0.01} for i, code in enumerate(main_hold)})
    signals[semi_hold] = {"action": "HOLD", "confidence": 0.99}
    signals[bench_hold[0]] = {"action": "HOLD", "confidence": 0.1}
    sectors = {semi_hold: settings.SEMICONDUCTOR_SECTOR_NAME}
    state = {
        "market_data": market_data,
        "current_holdings": {},
        "signal_analysis": signals,
        "selected_stocks": selected,
        "bench_stocks": bench_buy + bench_hold,
        "account_value": account_value,
        "current_cash": account_value,
        "stock_details": {},
        "candidate_pool": [{"code": c, "sector": sectors.get(c, f"產業{i % 8}")} for i, c in enumerate(market_data)],
        "semiconductor_risk_off": {"active": True},
    }
    allocator = AllocatorAgent(layer2_scores_loader=lambda: {code: 50.0 for code in market_data})

    result = allocator.run(with_trade_limits(state))
    held = {c for c, p in result["allocation_plan"].items() if p["target_shares"] > 0}
    relaxed = {limit["code"] for limit in result["trade_limits"] if limit["kind"] == "relax"}

    assert len(held) >= settings.SELECTOR_TARGET_MIN
    assert held.isdisjoint(pool_only)  # 沒被 Selector 選進來的，技術面再強也不補
    assert semi_hold not in held  # 防禦期半導體不補，信心度再高也不行
    assert set(bench_buy) <= held  # 候補 BUY 優先於主名單 HOLD
    assert main_hold[-1] not in held and bench_hold[0] not in held  # 信心度最低的排在後面，沒輪到
    assert semi_hold not in relaxed  # 讓了也配不到錢的不讓，帳本不留沒作用的讓步


# INTG-16：★ 電信防禦白名單不在候選池也要抓行情（#32 10/21 發現 2412、4904 換進來卻沒信號、配 0%）：
# 價格資料 → Selector 換進來的電信股 → Strategist 有信號
def test_intg16_telecom_whitelist_gets_market_data_and_signal(monkeypatch):
    import orchestrator

    requested: list[str] = []

    class FakeLoader:
        def load_market_data(self, codes, date, include_trade_date_prices=True):
            requested.extend(codes)
            return {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in codes}

        def load_market_condition(self, date):
            return {"is_large_decline": False, "index_change_pct": 0.0, "volatility_level": "NORMAL"}

    monkeypatch.setattr(orchestrator, "MarketDataLoader", FakeLoader)
    state = {
        "date": "2026-10-21",
        "candidate_pool": [{"code": "3045", "sector": "通信網路業"}, {"code": "2881", "sector": "金融保險"}],
        "current_holdings": {},
    }
    state.update(orchestrator.load_market_data_node(state))

    assert set(settings.TELECOM_DEFENSIVE_WHITELIST) <= set(requested)

    state.update({
        "selected_stocks": ["2881", *settings.TELECOM_DEFENSIVE_WHITELIST],
        "decision_sources": {},
    })
    signals = StrategistAgent(gemini_client=StubGeminiClient()).run(state)["signal_analysis"]
    assert set(settings.TELECOM_DEFENSIVE_WHITELIST) <= set(signals)
