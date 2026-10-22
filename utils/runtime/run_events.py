"""
每晚作業的異常事件：把 settle.py、main.py 各階段的結果翻成「要人注意的事」。

背景（#21）：異常原本散在 stdout、logs/daily_log_*.json、inference_narration_*.json、
current_portfolio.json 的 datapack 欄位，有些（0050、SOX 缺資料）完全靜默。
/daily-run skill 只讀 logs/events/{作業日}.jsonl 這一個檔就要能判斷能不能上傳，
所以這裡把各處結果統一翻成固定格式的事件；寫檔由 utils/runtime/logger.py 的 RunEventLog 負責。

這裡全是純函數（輸入結果 dict、輸出事件 list），不碰檔案也不連網路，方便測試。

嚴重程度：
    info   ：正常的摘要數字，不需要處理
    warn   ：上傳前要看一眼（例：退回模板、個股缺 K 棒被排除）
    error  ：上傳前一定要先處理或確認（例：合規沒過、整批作廢、現金超過官方上限）
    fatal  ：D-Plan 沒產生或程式中途失敗，今晚沒有東西可以上傳
"""

from config import settings
from utils.data.datapack import OUTCOME_NONE, OUTCOME_UNKNOWN, OUTCOME_VOIDED

INFO, WARN, ERROR, FATAL = "info", "warn", "error", "fatal"

STAGE_SETTLE, STAGE_PREMARKET, STAGE_PIPELINE, STAGE_DPLAN, STAGE_TRACKER = (
    "settle",
    "premarket",
    "pipeline",
    "dplan",
    "tracker",
)

OFFICIAL_INCIDENT_FAIL = "fail"

FINAL_DECISION_ACCEPT = "ACCEPT"
FINAL_DECISION_FALLBACK_TO_CASH = "FALLBACK_TO_CASH"
COMPLIANCE_FAILED_STATUSES = ("FAIL", "CRITICAL")
LLM_SOURCE = "llm"


def make_event(stage: str, severity: str, code: str, message: str, detail: dict | None = None) -> dict:
    return {"stage": stage, "severity": severity, "code": code, "message": message, "detail": detail or {}}


# ---------- 結算（settle.py） ----------


def collect_settlement_events(result: dict, own_warning_count: int | None = None) -> list[dict]:
    """settle.py 的 import_datapack() 結果 → 事件。

    own_warning_count：自己 warning_log 記的正賽警告天數；給了就跟官方違規天數對帳。
    """

    snapshot, pack = result["snapshot"], result["pack"]
    events = [_settlement_summary_event(snapshot, pack)]
    events += _previous_orders_events(pack)
    events += _official_compliance_events(pack)
    events += _warning_count_mismatch_events(pack, own_warning_count)
    events += _cash_ratio_after_settlement_events(snapshot)

    if pack.get("missing"):
        events.append(
            make_event(
                STAGE_SETTLE, WARN, "DATAPACK_MISSING_FIELDS",
                f"資料包標示缺少：{'、'.join(pack['missing'])}（部分官方檢核會標成 skipped）",
                {"missing": pack["missing"]},
            )
        )
    if result["unfilled_codes"]:
        events.append(
            make_event(
                STAGE_SETTLE, WARN, "ORDERS_UNFILLED",
                f"委託 {result['order_count']} 筆，未成交 {len(result['unfilled_codes'])} 筆：{'、'.join(result['unfilled_codes'])}",
                {"unfilled_codes": result["unfilled_codes"]},
            )
        )
    for line in result["differences"]:
        events.append(
            make_event(STAGE_SETTLE, WARN, "SETTLEMENT_DIFFERENCE", f"跟自己模擬的結算有差異（以資料包為準）：{line}")
        )
    for warning in result["warnings"]:
        events.append(make_event(STAGE_SETTLE, WARN, "SETTLEMENT_WARNING", warning))
    return events


def _settlement_summary_event(snapshot: dict, pack: dict) -> dict:
    cash_ratio = _cash_ratio(snapshot)
    source = "練習模擬資料包" if "_NOTE" in pack else "主辦方資料包"
    return make_event(
        STAGE_SETTLE, INFO, "SETTLEMENT_SUMMARY",
        f"結算 {snapshot['date']}（{source}）：持股 {len(snapshot['holdings'])} 檔，"
        f"現金比例 {cash_ratio:.2%}，可交易淨值 {snapshot['account_value']:,.0f}",
        {
            "settled_date": snapshot["date"],
            "next_trade_date": pack["trade_date"],
            "holdings_count": len(snapshot["holdings"]),
            "cash_ratio": round(cash_ratio, 4),
            "account_value": snapshot["account_value"],
            "is_mock": "_NOTE" in pack,
        },
    )


def _previous_orders_events(pack: dict) -> list[dict]:
    orders = pack["prev_day_orders"]
    outcome = orders.get("outcome")
    if outcome == OUTCOME_VOIDED:
        reasons = orders.get("void_reasons") or []
        return [
            make_event(
                STAGE_SETTLE, ERROR, "PREV_ORDERS_VOIDED",
                f"前一交易日委託整批作廢：{'、'.join(reasons)}", {"void_reasons": reasons},
            )
        ]
    if outcome == OUTCOME_NONE:
        return [make_event(STAGE_SETTLE, ERROR, "PREV_ORDERS_NONE", "前一交易日沒有繳交（沒有委託）")]
    if outcome == OUTCOME_UNKNOWN:
        # 程式目前照「已成交」繼續結算，結果不一定對，要人確認
        return [
            make_event(
                STAGE_SETTLE, WARN, "PREV_ORDERS_UNKNOWN",
                "前一交易日委託結果尚未判定：股數、現金照資料包；跟模擬對不上的檔位，成本價與持有天數沿用盤前紀錄，請到後台確認是否成交",
            )
        ]
    excluded = orders.get("excluded_codes") or []
    if excluded:
        return [
            make_event(
                STAGE_SETTLE, WARN, "PREV_ORDERS_EXCLUDED",
                f"前一交易日部分委託未成交（缺均價）：{'、'.join(excluded)}", {"excluded_codes": excluded},
            )
        ]
    return []


def _official_compliance_events(pack: dict) -> list[dict]:
    """violations／notices 是累計數字，只把結算日當天新增的 incident 逐筆列出來。"""

    compliance = pack["compliance"]
    events = [
        make_event(
            STAGE_SETTLE, INFO, "OFFICIAL_COMPLIANCE_TOTAL",
            f"官方累計：違規 {compliance.get('violations', 0)} 天、異常提示 {compliance.get('notices', 0)} 列",
            {"violations": compliance.get("violations", 0), "notices": compliance.get("notices", 0)},
        )
    ]
    for incident in compliance.get("incidents", []):
        if incident.get("date") != pack.get("as_of_date"):
            continue
        is_fail = incident.get("status") == OFFICIAL_INCIDENT_FAIL
        events.append(
            make_event(
                STAGE_SETTLE, ERROR if is_fail else WARN,
                "OFFICIAL_VIOLATION" if is_fail else "OFFICIAL_NOTICE",
                f"官方{'違規' if is_fail else '異常提示'}（{incident.get('check_code')}）：{incident.get('message')}",
                incident,
            )
        )
    return events


def _warning_count_mismatch_events(pack: dict, own_warning_count: int | None) -> list[dict]:
    """官方違規天數是取消資格的依據；自己的 warning_log 只看得到盤前合規檢查與有沒有交，
    看不到超賣、引用鏈斷裂這類主辦方事後判定的違規，兩邊不一致時以官方為準。
    練習的模擬資料包是從 warning_log 產生的，跟自己比沒有意義，跳過。"""

    if own_warning_count is None or "_NOTE" in pack:
        return []
    official_violations = pack["compliance"].get("violations", 0)
    if official_violations == own_warning_count:
        return []
    return [
        make_event(
            STAGE_SETTLE, ERROR, "WARNING_COUNT_MISMATCH",
            f"官方違規 {official_violations} 天，自己的警告紀錄 {own_warning_count} 天，不一致（取消資格以官方為準，"
            f"累積 {settings.MAX_WARNING_STRIKES} 次退賽）",
            {"official_violations": official_violations, "own_warning_count": own_warning_count},
        )
    ]


def _cash_ratio_after_settlement_events(snapshot: dict) -> list[dict]:
    cash_ratio = _cash_ratio(snapshot)
    if cash_ratio < settings.CASH_RATIO_MAX:
        return []
    return [
        make_event(
            STAGE_SETTLE, ERROR, "CASH_RATIO_ABOVE_LIMIT",
            f"結算後現金比例 {cash_ratio:.2%}，達官方上限 {settings.CASH_RATIO_MAX:.0%}",
            {"cash_ratio": round(cash_ratio, 4), "limit": settings.CASH_RATIO_MAX},
        )
    ]


def _cash_ratio(snapshot: dict) -> float:
    return snapshot["cash"] / snapshot["account_value"] if snapshot["account_value"] else 0.0


# ---------- 決策流程（main.py 的 pipeline） ----------


def collect_pipeline_events(final_state: dict) -> list[dict]:
    """LangGraph 跑完後的 final_state → 事件。"""

    events = [make_event(STAGE_PIPELINE, WARN, "PIPELINE_ERROR", error) for error in final_state.get("errors", [])]
    events += _market_signal_events(final_state)
    events += _holding_market_data_missing_events(final_state)
    events += _llm_decision_source_events(final_state.get("decision_sources", {}))
    events += _compliance_events(final_state.get("compliance_check", {}).get("checks", {}))
    events += _allocation_events(final_state.get("allocation_summary", {}))
    events.append(_final_decision_event(final_state))
    return events


def _market_signal_events(final_state: dict) -> list[dict]:
    """0050、SOX 抓不到時程式用中性值繼續跑、不報錯，這裡補上提示。"""

    events = []
    market_condition = final_state.get("market_condition", {})
    if not market_condition.get("index_data_available", True):
        events.append(
            make_event(
                STAGE_PIPELINE, WARN, "INDEX_0050_MISSING",
                "大盤代理 0050 前一交易日資料未取得，漲跌以 0% 處理（大跌日保護不會觸發）",
            )
        )
    risk_off = final_state.get("semiconductor_risk_off", {})
    if risk_off and risk_off.get("sox_cumulative_return_pct") is None:
        events.append(
            make_event(
                STAGE_PIPELINE, WARN, "SOX_MISSING",
                "費城半導體 SOX 抓不到，半導體防禦模式本次視為沒有觸發，D-Plan 不列 SOX 觀察",
            )
        )
    return events


def _holding_market_data_missing_events(final_state: dict) -> list[dict]:
    """持股抓不到行情（#29）：Strategist 強制 HOLD、停損無法檢查；Allocator 沒股價會跳過這檔，
    D-Plan「每檔持股都要列出」的覆蓋檢查不會過，當天交不出 D-Plan——使用者 2026-10-19 決定人工處理，
    不讓程式用估計價格補，所以報 ERROR。
    """

    missing_codes = sorted(
        code for code in final_state.get("current_holdings", {}) if not final_state.get("market_data", {}).get(code)
    )
    if not missing_codes:
        return []
    return [
        make_event(
            STAGE_PIPELINE, ERROR, "HOLDING_MARKET_DATA_MISSING",
            f"持股缺行情：{'、'.join(missing_codes)}。停損無法檢查，D-Plan 覆蓋檢查不會過，"
            "需人工確認停牌或資料源失敗後處理",
            {"codes": missing_codes},
        )
    ]


def _llm_decision_source_events(decision_sources: dict) -> list[dict]:
    return [
        make_event(
            STAGE_PIPELINE, WARN, "LLM_DECISION_FALLBACK",
            f"{agent} 沒有用到 LLM，改用規則版：{source}", {"agent": agent, "source": source},
        )
        for agent, source in decision_sources.items()
        if source != LLM_SOURCE and agent != "selector"  # selector 本來就是規則版，source 記的是名單來源
    ]


def _compliance_events(checks: dict) -> list[dict]:
    events = []
    for check_name, check_result in checks.items():
        if not isinstance(check_result, dict):
            continue
        if check_result.get("status") in COMPLIANCE_FAILED_STATUSES:
            events.append(
                make_event(
                    STAGE_PIPELINE, ERROR, "COMPLIANCE_FAIL",
                    f"合規檢查 {check_name} 沒過：{check_result.get('message') or check_result.get('status')}",
                    {"check": check_name, **_without_tracker(check_result)},
                )
            )
    grace_period_codes = checks.get("single_stock_overage", {}).get("grace_period_codes") or []
    if grace_period_codes:
        events.append(
            make_event(
                STAGE_PIPELINE, WARN, "SINGLE_STOCK_OVERAGE_GRACE",
                f"單股超限寬限期中（第 {settings.SINGLE_STOCK_OVERAGE_GRACE_TRADING_DAYS + 1} 天仍超限會記警告）："
                f"{'、'.join(grace_period_codes)}",
                {"codes": grace_period_codes},
            )
        )
    return events


def _without_tracker(check_result: dict) -> dict:
    return {key: value for key, value in check_result.items() if key != "updated_tracker"}


def _allocation_events(allocation_summary: dict) -> list[dict]:
    events = []
    deferred_codes = allocation_summary.get("deferred_codes") or []
    if deferred_codes:
        events.append(
            make_event(
                STAGE_PIPELINE, WARN, "CHANGES_DEFERRED",
                f"當天異動超過 {settings.DPLAN_MAX_DAILY_CHANGES} 檔上限，延後：{'、'.join(deferred_codes)}",
                {"codes": deferred_codes},
            )
        )
    cash_ratio = allocation_summary.get("cash_ratio")
    if cash_ratio is not None and cash_ratio < settings.CASH_INSUFFICIENT_RATIO:
        events.append(
            make_event(
                STAGE_PIPELINE, WARN, "PLANNED_CASH_BELOW_SAFETY",
                f"委託後預估現金比例 {cash_ratio:.2%}，低於安全水位 {settings.CASH_INSUFFICIENT_RATIO:.0%}（非違規）",
                {"cash_ratio": cash_ratio},
            )
        )
    return events


def _final_decision_event(final_state: dict) -> dict:
    status = final_state.get("final_decision", {}).get("final_decision", {}).get("status", "UNKNOWN")
    if status == FINAL_DECISION_ACCEPT:
        severity = INFO
    elif status == FINAL_DECISION_FALLBACK_TO_CASH:
        severity = ERROR
    else:
        severity = WARN
    summary = final_state.get("allocation_summary", {})
    return make_event(
        STAGE_PIPELINE, severity, "FINAL_DECISION",
        f"最終判定 {status}，預估持股 {summary.get('total_stocks', '?')} 檔、現金比例 {summary.get('cash_ratio', 0):.2%}",
        {
            "status": status,
            "risk_score": final_state.get("risk_assessment", {}).get("risk_score"),
            "compliance_status": final_state.get("compliance_check", {}).get("compliance_status"),
            "total_stocks": summary.get("total_stocks"),
            "cash_ratio": summary.get("cash_ratio"),
        },
    )


def collect_selection_change_events(previous_codes: list[str] | None, today_codes: list[str]) -> list[dict]:
    """Layer3 選股名單跟昨天讀到的不一樣 → warn，請人確認是換週選股、不是讀錯名單（#33）。

    比的是安全閥、防禦換股之前的原始名單，每天的微調不算。不看重疊多少：每週正常
    重跑也會幾乎全換（9/25→10/16 只重疊 6/27 檔），分不出跟讀錯檔的差別。

    Args:
        previous_codes: 記憶庫裡昨天的名單；None＝還沒有紀錄（第一次跑），不比。
        today_codes: 今天讀到的名單。
    """

    if previous_codes is None or set(previous_codes) == set(today_codes):
        return []
    added = sorted(set(today_codes) - set(previous_codes))
    removed = sorted(set(previous_codes) - set(today_codes))
    overlap_count = len(set(today_codes) & set(previous_codes))
    message = (
        f"選股名單跟昨天不一樣：重疊 {overlap_count}/{len(today_codes)} 檔，新進 {len(added)} 檔、移出 {len(removed)} 檔。"
        f"剛重跑每週選股就是正常的；不是的話先別上傳，檢查名單檔 {settings.LAYER3_FINAL_SELECTION_PATH}"
    )
    return [make_event(STAGE_PIPELINE, WARN, "SELECTION_LIST_CHANGED", message, {"added": added, "removed": removed})]


# ---------- D-Plan 撰寫與驗證 ----------


def collect_dplan_events(
    dplan: dict | None,
    dplan_path: str,
    validation_error: str | None,
    narration_log: dict[str, dict],
) -> list[dict]:
    """D-Plan 組裝、LLM 撰寫、官方 schema 與語意驗證的結果 → 事件。"""

    events = _narration_events(narration_log)
    if validation_error is not None:
        events.append(
            make_event(
                STAGE_DPLAN, FATAL, "DPLAN_VALIDATION_FAILED",
                "D-Plan 驗證沒過，沒有產生檔案（今晚沒有東西可以上傳）",
                {"errors": validation_error},
            )
        )
        return events
    if dplan is not None:
        events.append(
            make_event(
                STAGE_DPLAN, INFO, "DPLAN_WRITTEN",
                f"D-Plan 已產生並通過驗證：委託 {len(dplan.get('orders', []))} 筆",
                {"path": dplan_path, "order_count": len(dplan.get("orders", []))},
            )
        )
    return events


def _narration_events(narration_log: dict[str, dict]) -> list[dict]:
    if not narration_log:
        return [
            make_event(
                STAGE_DPLAN, WARN, "NARRATION_LLM_OFF",
                "D-Plan 說明文字全部用模板（LLM 關閉或不可用）",
            )
        ]
    fallback_keys = [key for key, result in narration_log.items() if result.get("source") != LLM_SOURCE]
    passed_count = len(narration_log) - len(fallback_keys)
    events = [
        make_event(
            STAGE_DPLAN, INFO, "NARRATION_SUMMARY",
            f"D-Plan 文字 LLM 撰寫 {passed_count}/{len(narration_log)} 段通過驗證",
            {"passed": passed_count, "total": len(narration_log)},
        )
    ]
    for key in fallback_keys:
        failures = narration_log[key].get("failures", [])
        events.append(
            make_event(
                STAGE_DPLAN, WARN, "NARRATION_FALLBACK",
                f"{key} 的說明文字退回模板（嘗試 {narration_log[key].get('attempts', 0)} 次）",
                {"key": key, "failures": failures},
            )
        )
    return events


# ---------- 跨日追蹤 ----------


def collect_tracker_events(
    submission_progress: dict, warning_progress: dict, active_share_progress: dict
) -> list[dict]:
    return [
        _submission_event(submission_progress),
        _warning_strike_event(warning_progress),
        _active_share_streak_event(active_share_progress),
    ]


def _submission_event(progress: dict) -> dict:
    severity = INFO if progress.get("still_qualifiable", True) else ERROR
    return make_event(STAGE_TRACKER, severity, "SUBMISSION_PROGRESS", progress["summary"], _without_summary(progress))


def _warning_strike_event(progress: dict) -> dict:
    total = progress.get("total_warnings", 0)
    if progress.get("disqualified") or progress.get("remaining_strikes", settings.MAX_WARNING_STRIKES) <= 1:
        severity = ERROR
    elif total > 0:
        severity = WARN
    else:
        severity = INFO
    return make_event(STAGE_TRACKER, severity, "WARNING_STRIKES", progress["summary"], _without_summary(progress))


def _active_share_streak_event(progress: dict) -> dict:
    if progress.get("disqualified"):
        severity = ERROR
    elif progress.get("consecutive_fail_days", 0) > 0:
        severity = ERROR  # 沒有容錯：明天再低於門檻就取消資格
    else:
        severity = INFO
    return make_event(
        STAGE_TRACKER, severity, "ACTIVE_SHARE_STREAK", progress["summary"], _without_summary(progress)
    )


def _without_summary(progress: dict) -> dict:
    return {key: value for key, value in progress.items() if key != "summary"}
