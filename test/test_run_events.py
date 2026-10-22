"""#21 統一異常事件檔：utils/runtime/run_events.py 的事件轉換（純函數）＋ utils/runtime/logger.py 的 RunEventLog 寫檔，
以及 settle.py／main.py 入口點的 RUN_START／RUN_END。全部寫到 tmp_path（conftest 的 autouse fixture），不連網路。
"""

import json
import sys

from config import settings
from utils.runtime.logger import RunEventLog
from utils.runtime.run_events import (
    collect_dplan_events,
    collect_pipeline_events,
    collect_settlement_events,
    collect_tracker_events,
)


def _read_events(work_date: str) -> list[dict]:
    path = settings.EVENTS_DIR / f"{work_date}.jsonl"
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def _codes(events: list[dict]) -> list[str]:
    return [event["code"] for event in events]


def _by_code(events: list[dict], code: str) -> dict:
    return next(event for event in events if event["code"] == code)


def _settlement_result(
    cash: float = 100.0,
    account_value: float = 1000.0,
    outcome: str = "executed",
    incidents: list[dict] | None = None,
    missing: list[str] | None = None,
) -> dict:
    return {
        "snapshot": {"date": "2026-10-15", "cash": cash, "account_value": account_value, "holdings": {"2330": {}, "2317": {}}},
        "pack": {
            "trade_date": "2026-10-16",
            "as_of_date": "2026-10-15",
            "missing": missing or [],
            "prev_day_orders": {"outcome": outcome, "void_reasons": ["oversell"], "excluded_codes": []},
            "compliance": {"violations": 1, "notices": 0, "incidents": incidents or []},
        },
        "differences": [],
        "warnings": [],
        "order_count": 3,
        "unfilled_codes": [],
    }


# EVNT-01: 每筆事件當下就追加一行 JSONL；settle.py 與 main.py 同一晚寫同一個檔，不互相覆蓋
def test_evnt01_event_log_appends_one_line_per_event_to_shared_file():
    settle_log = RunEventLog("2026-10-15", "settle.py")
    settle_log.run_start({"date": "2026-10-15"})
    settle_log.run_end(0)
    main_log = RunEventLog("2026-10-15", "main.py")
    main_log.run_start({"date": "2026-10-16"})
    main_log.run_end(1)

    events = _read_events("2026-10-15")
    assert [(e["program"], e["code"]) for e in events] == [
        ("settle.py", "RUN_START"),
        ("settle.py", "RUN_END"),
        ("main.py", "RUN_START"),
        ("main.py", "RUN_END"),
    ]
    assert events[1]["severity"] == "info"
    assert events[3]["severity"] == "fatal"  # exit 1＝今晚這段失敗
    assert all("timestamp" in e for e in events)


# EVNT-02: 正常結算只有摘要；現金 25%（1000 淨值、250 現金）剛好達官方上限也要報 error
def test_evnt02_settlement_cash_ratio_at_official_limit_is_error():
    normal = collect_settlement_events(_settlement_result(cash=100.0))
    assert "CASH_RATIO_ABOVE_LIMIT" not in _codes(normal)
    assert _by_code(normal, "SETTLEMENT_SUMMARY")["detail"]["cash_ratio"] == 0.1

    at_limit = collect_settlement_events(_settlement_result(cash=250.0))
    assert _by_code(at_limit, "CASH_RATIO_ABOVE_LIMIT")["severity"] == "error"


# EVNT-03: 前一交易日整批作廢＝error；結果未判定＝warn（程式照已成交處理，要人確認）
def test_evnt03_previous_orders_voided_and_unknown():
    voided = collect_settlement_events(_settlement_result(outcome="voided"))
    assert _by_code(voided, "PREV_ORDERS_VOIDED")["severity"] == "error"
    assert _by_code(voided, "PREV_ORDERS_VOIDED")["detail"]["void_reasons"] == ["oversell"]

    unknown = collect_settlement_events(_settlement_result(outcome="unknown"))
    assert _by_code(unknown, "PREV_ORDERS_UNKNOWN")["severity"] == "warn"


# EVNT-04: 官方 incidents 是累計清單，只列結算日當天新增的；fail＝error、warn＝warn
def test_evnt04_only_incidents_of_settled_date_are_listed():
    incidents = [
        {"date": "2026-10-14", "check_code": "cash_ratio", "status": "fail", "message": "舊的"},
        {"date": "2026-10-15", "check_code": "oversell", "status": "fail", "message": "賣超"},
        {"date": "2026-10-15", "check_code": "cash_ratio", "status": "warn", "message": "現金偏高"},
    ]
    events = collect_settlement_events(_settlement_result(incidents=incidents, missing=["prev_close"]))
    assert _codes(events).count("OFFICIAL_VIOLATION") == 1
    assert _by_code(events, "OFFICIAL_VIOLATION")["detail"]["check_code"] == "oversell"
    assert _by_code(events, "OFFICIAL_NOTICE")["severity"] == "warn"
    assert _by_code(events, "DATAPACK_MISSING_FIELDS")["detail"]["missing"] == ["prev_close"]


def _final_state(**overrides) -> dict:
    state = {
        "errors": [],
        "market_condition": {"index_data_available": True},
        "semiconductor_risk_off": {"sox_cumulative_return_pct": -3.2},
        "decision_sources": {"selector": "deterministic_layer3", "strategist": "llm", "meta_report": "llm"},
        "compliance_check": {"compliance_status": "PASS", "checks": {"cash_ratio": {"status": "PASS"}}},
        "allocation_summary": {"total_stocks": 24, "cash_ratio": 0.125, "deferred_codes": []},
        "risk_assessment": {"risk_score": 2.0},
        "final_decision": {"final_decision": {"status": "ACCEPT"}},
    }
    state.update(overrides)
    return state


# EVNT-05: 一切正常時，pipeline 只留一筆 info 的最終判定；selector 的 deterministic 來源不算 LLM 退回
def test_evnt05_clean_pipeline_only_reports_final_decision():
    events = collect_pipeline_events(_final_state())
    assert _codes(events) == ["FINAL_DECISION"]
    assert events[0]["severity"] == "info"


# EVNT-06: ★ 0050、SOX 缺資料原本完全靜默（例外被吞掉），事件檔要補上 warn
def test_evnt06_missing_index_and_sox_become_warnings():
    events = collect_pipeline_events(
        _final_state(
            market_condition={"index_data_available": False},
            semiconductor_risk_off={"sox_cumulative_return_pct": None},
        )
    )
    assert _by_code(events, "INDEX_0050_MISSING")["severity"] == "warn"
    assert _by_code(events, "SOX_MISSING")["severity"] == "warn"


# EVNT-07: 合規沒過＝error 並附原因；單股寬限中、異動延後、LLM 退回規則版＝warn；最終判定帶警告＝warn
def test_evnt07_compliance_fail_and_warnings():
    checks = {
        "cash_ratio": {"status": "FAIL", "message": "現金 26.0% 超過 25% 上限"},
        "single_stock_overage": {"status": "PASS", "grace_period_codes": ["2454"], "updated_tracker": {"x": 1}},
    }
    events = collect_pipeline_events(
        _final_state(
            errors=["2603: yfinance 缺 2026-10-14 行情，交易所也查不到，排除這檔"],
            compliance_check={"compliance_status": "FAIL_BUT_PROCEED", "checks": checks},
            allocation_summary={"total_stocks": 24, "cash_ratio": 0.26, "deferred_codes": ["1101"]},
            decision_sources={"strategist": "fallback_call_failed: timeout", "meta_report": "llm"},
            final_decision={"final_decision": {"status": "ACCEPT_WITH_COMPLIANCE_WARNING"}},
        )
    )
    compliance_fail = _by_code(events, "COMPLIANCE_FAIL")
    assert compliance_fail["severity"] == "error"
    assert "26.0%" in compliance_fail["message"]
    assert _by_code(events, "SINGLE_STOCK_OVERAGE_GRACE")["detail"]["codes"] == ["2454"]
    assert "updated_tracker" not in _by_code(events, "SINGLE_STOCK_OVERAGE_GRACE")["detail"]
    assert _by_code(events, "CHANGES_DEFERRED")["detail"]["codes"] == ["1101"]
    assert _by_code(events, "LLM_DECISION_FALLBACK")["detail"]["agent"] == "strategist"
    assert _by_code(events, "PIPELINE_ERROR")["severity"] == "warn"
    assert _by_code(events, "FINAL_DECISION")["severity"] == "warn"


# EVNT-08: 最終判定降級為現金＝error
def test_evnt08_fallback_to_cash_is_error():
    events = collect_pipeline_events(_final_state(final_decision={"final_decision": {"status": "FALLBACK_TO_CASH"}}))
    assert _by_code(events, "FINAL_DECISION")["severity"] == "error"


# EVNT-09: ★ D-Plan 驗證沒過＝fatal（今晚沒有檔案可以上傳），錯誤細項要進事件，不能只留在 daily_log
def test_evnt09_dplan_validation_failure_is_fatal_with_details():
    narration_log = {"2330": {"source": "llm", "attempts": 1, "failures": []}}
    events = collect_dplan_events(None, "", "D-Plan 驗證失敗，共 1 項：[schema] orders/0：缺欄位", narration_log)
    failure = _by_code(events, "DPLAN_VALIDATION_FAILED")
    assert failure["severity"] == "fatal"
    assert "[schema]" in failure["detail"]["errors"]
    assert "DPLAN_WRITTEN" not in _codes(events)


# EVNT-10: LLM 撰寫 2 段中 1 段退回模板：摘要 1/2，退回的那段附失敗原因；沒用 LLM 也要明講
def test_evnt10_narration_fallback_and_llm_off():
    narration_log = {
        "2330": {"source": "llm", "attempts": 1, "failures": []},
        "market_view": {"source": "fallback", "attempts": 3, "failures": ["寫手輸出無法使用：timeout"]},
    }
    dplan = {"orders": [{"ticker": "2330"}, {"ticker": "2317"}]}
    events = collect_dplan_events(dplan, "reports/D-Plan.json", None, narration_log)
    assert _by_code(events, "NARRATION_SUMMARY")["detail"] == {"passed": 1, "total": 2}
    fallback = _by_code(events, "NARRATION_FALLBACK")
    assert fallback["detail"]["key"] == "market_view"
    assert fallback["detail"]["failures"] == ["寫手輸出無法使用：timeout"]
    assert _by_code(events, "DPLAN_WRITTEN")["detail"]["order_count"] == 2

    llm_off = collect_dplan_events(dplan, "reports/D-Plan.json", None, {})
    assert _by_code(llm_off, "NARRATION_LLM_OFF")["severity"] == "warn"


# EVNT-11: 跨日追蹤：Active Share 連續 1 天就是 error（沒有容錯）；警告 0 次＝info、2 次（剩 1 次）＝error
def test_evnt11_tracker_severities():
    submission = {"still_qualifiable": True, "summary": "已繳交 3 天"}
    no_warning = {"total_warnings": 0, "remaining_strikes": 3, "disqualified": False, "summary": "無"}
    two_warnings = {"total_warnings": 2, "remaining_strikes": 1, "disqualified": False, "summary": "2 次"}
    streak_one = {"consecutive_fail_days": 1, "disqualified": False, "summary": "連續 1 天"}
    streak_zero = {"consecutive_fail_days": 0, "disqualified": False, "summary": "沒有"}

    calm = collect_tracker_events(submission, no_warning, streak_zero)
    assert [e["severity"] for e in calm] == ["info", "info", "info"]
    assert "summary" not in calm[0]["detail"]

    tense = collect_tracker_events(submission, two_warnings, streak_one)
    assert _by_code(tense, "WARNING_STRIKES")["severity"] == "error"
    assert _by_code(tense, "ACTIVE_SHARE_STREAK")["severity"] == "error"


# EVNT-12: ★ settle.py 練習模式對非交易日直接拒絕：事件檔照樣留下 START、原因、END(fatal)
def test_evnt12_settle_rejects_non_trading_day_and_still_logs(monkeypatch):
    import settle as settle_module

    monkeypatch.setattr(settings, "TEST_MODE", True)
    monkeypatch.setattr(sys, "argv", ["settle.py", "--mode", "test", "--date", "2026-10-17"])  # 星期六
    assert settle_module.main() == 1

    events = _read_events("2026-10-17")
    assert _codes(events) == ["RUN_START", "NOT_TRADING_DAY", "RUN_END"]
    assert events[-1]["severity"] == "fatal"


# EVNT-13: settle.py 成功時把結算結果翻成事件寫進結算日的事件檔
def test_evnt13_settle_success_records_settlement_events(monkeypatch):
    import settle as settle_module

    monkeypatch.setattr(settings, "TEST_MODE", True)
    monkeypatch.setattr(sys, "argv", ["settle.py", "--mode", "test", "--date", "2026-10-15"])
    monkeypatch.setattr(settle_module, "find_datapack_to_settle", lambda date: "DataPack_16_2026-10-16.json")
    monkeypatch.setattr(settle_module, "settle_official", lambda path, force=False: _settlement_result(outcome="voided"))
    monkeypatch.setattr(settle_module, "describe_prev_day_orders", lambda pack: "")
    assert settle_module.main() == 0

    events = _read_events("2026-10-15")
    assert _codes(events)[0] == "RUN_START"
    assert "PREV_ORDERS_VOIDED" in _codes(events)
    assert events[-1]["code"] == "RUN_END" and events[-1]["severity"] == "info"


# EVNT-14: ★ main.py 中途失敗（例如持倉沒結算到 T-1）原本什麼紀錄都不留；
# 現在寫進 T-1 的事件檔（寫 10/16 的 D-Plan＝10/15 晚上的作業）：PIPELINE_FAILED + RUN_END(fatal)
def test_evnt14_main_pipeline_crash_is_logged_under_previous_trading_day(monkeypatch):
    import main as main_module
    from utils.settle.settlement import SettlementError

    def crash(date, **kwargs):
        raise SettlementError("持倉只結算到 2026-10-14")

    monkeypatch.setattr(sys, "argv", ["main.py", "--mode", "formal", "--date", "2026-10-16"])
    monkeypatch.setattr(main_module, "update_active_etf_holdings", lambda: None)
    monkeypatch.setattr(main_module, "run_pipeline", crash)
    assert main_module.main() == 1

    events = _read_events("2026-10-15")
    assert _codes(events) == ["RUN_START", "PIPELINE_FAILED", "RUN_END"]
    assert _by_code(events, "PIPELINE_FAILED")["detail"]["exception"] == "SettlementError"
    assert events[-1]["severity"] == "fatal"


# EVNT-15: ★ 官方違規天數跟自己的警告紀錄不一致＝error（取消資格以官方為準；
# 自己的紀錄看不到超賣、引用鏈斷裂這類事後判定，#21）
def test_evnt15_official_and_own_warning_count_mismatch_is_error():
    result = _settlement_result()  # 官方 violations=1
    result["pack"].pop("_NOTE", None)

    mismatch = collect_settlement_events(result, own_warning_count=0)
    event = _by_code(mismatch, "WARNING_COUNT_MISMATCH")
    assert event["severity"] == "error"
    assert event["detail"] == {"official_violations": 1, "own_warning_count": 0}

    assert "WARNING_COUNT_MISMATCH" not in _codes(collect_settlement_events(result, own_warning_count=1))


# EVNT-16: 練習的模擬資料包是從自己的 warning_log 產生的，不對帳
def test_evnt16_mock_datapack_skips_warning_count_check():
    result = _settlement_result()
    result["pack"]["_NOTE"] = "練習模擬"
    assert "WARNING_COUNT_MISMATCH" not in _codes(collect_settlement_events(result, own_warning_count=0))


# EVNT-17: ★ settle.py 找不到資料包 → SETTLE_FAILED（fatal），訊息寫要放哪裡（#33）
def test_evnt17_settle_without_datapack_is_fatal(monkeypatch):
    import settle as settle_module

    monkeypatch.setattr(settings, "TEST_MODE", True)
    monkeypatch.setattr(sys, "argv", ["settle.py", "--mode", "test", "--date", "2026-10-15"])
    assert settle_module.main() == 1

    events = _read_events("2026-10-15")
    failed = [event for event in events if event["code"] == "SETTLE_FAILED"]
    assert failed and failed[0]["severity"] == "fatal" and "找不到" in failed[0]["message"]


# EVNT-18: ★ --mode 跟實際生效的 TEST_MODE 不一致（settings 先被 import）就不執行
def test_evnt18_mode_mismatch_is_fatal(monkeypatch):
    import settle as settle_module

    monkeypatch.setattr(settings, "TEST_MODE", False)
    monkeypatch.setattr(sys, "argv", ["settle.py", "--mode", "test", "--date", "2026-10-15"])
    assert settle_module.main() == 1
    assert "MODE_MISMATCH" in _codes(_read_events("2026-10-15"))


# EVNT-19: ★ Layer3 名單跟昨天不同才警告；順序不同、沒有昨天紀錄都不警告（#33）
def test_evnt19_selection_list_change_warns_only_when_set_differs():
    from utils.runtime.run_events import collect_selection_change_events

    assert collect_selection_change_events(None, ["2330", "2317"]) == []
    assert collect_selection_change_events(["2317", "2330"], ["2330", "2317"]) == []

    events = collect_selection_change_events(["2330", "2317", "1216"], ["2330", "2382", "2880"])
    assert [event["code"] for event in events] == ["SELECTION_LIST_CHANGED"]
    assert events[0]["severity"] == "warn"
    assert "重疊 1/3 檔" in events[0]["message"]
    assert events[0]["detail"] == {"added": ["2382", "2880"], "removed": ["1216", "2317"]}
