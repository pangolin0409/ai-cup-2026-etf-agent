"""
主入口點 - 每日寫 D-Plan（T-1 晚上～T 開盤前執行）

只寫 D-Plan、不回寫持倉：T 開盤前 T 的成交均價還不存在，結算交給 T 收盤後
的 settle.py（見 utils/settle/portfolio_writer.py 模組說明）。每天晚上的順序是
先 settle.py 結算今天，再 main.py 寫明天。

用法：
    python main.py --mode test --date 2026-10-23     # 主辦方測試帳戶
    python main.py --mode formal --date 2026-10-27   # 正式；不給 --date 時預設今天
"""

if __name__ == "__main__":
    # 模式決定 settings 的路徑，要在 import settings 之前設好
    from config.run_mode import apply_mode_from_argv

    apply_mode_from_argv()

import argparse
import sys
from datetime import date as date_cls
from pathlib import Path

from agents.selector import load_layer3_final_selection
from config import settings
from config.run_mode import MODE_TEST, add_mode_argument
from orchestrator import build_orchestrator
from utils.rules.active_share_streak import check_active_share_streak_progress, update_active_share_streak
from utils.data.holdings_reconciliation import fetch_official_holdings
from utils.dplan.builder import build_dplan, write_dplan
from utils.dplan.common import DPlanValidationError, now_taipei_iso
from utils.dplan.validation import validate_dplan
from utils.runtime.logger import PipelineLogger, RunEventLog
from utils.data.macro_risk_signals import evaluate_semiconductor_risk_off
from utils.data.market_data import MarketDataLoader
from utils.runtime.run_events import (
    FATAL,
    STAGE_PREMARKET,
    WARN,
    collect_dplan_events,
    collect_pipeline_events,
    collect_selection_change_events,
    collect_tracker_events,
    make_event,
)
from utils.settle.settlement import build_plan_record, ensure_portfolio_settled_for_plan, save_plan_record
from update_active_etf_holdings import update_active_etf_holdings
from utils.settle.memory_store import (
    attach_position_memory,
    build_memory_proposal,
    load_memory_store,
    memory_to_pipeline_inputs,
)
from utils.runtime.state_manager import apply_node_update, create_initial_state
from utils.rules.submission_tracker import check_submission_progress
from utils.runtime.report_paths import reports_dir_for_plan, work_date_for_plan
from utils.runtime.trading_calendar import is_market_holiday, is_weekend
from utils.rules.warning_tracker import (
    check_warning_progress,
    evaluate_daily_warning,
    load_warning_log,
    save_warning_log,
    update_warning_log,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="台股量化投資 AI Agent 每日決策流程")
    add_mode_argument(parser)
    parser.add_argument(
        "--date", default=date_cls.today().isoformat(), help="交易日期，格式 YYYY-MM-DD（預設今天）"
    )
    parser.add_argument(
        "--allow-non-trading-day",
        action="store_true",
        help="允許針對週六/週日執行（正常情況不需要，只有回放歷史情境測試才用；"
        "yfinance 查週末會悄悄回傳上一個交易日的舊資料，不會報錯，容易誤判成真的有跑到那天）",
    )
    return parser.parse_args()


def _run_and_log_each_step(graph, initial_state: dict, logger: PipelineLogger) -> dict:
    """用 LangGraph 的 stream(stream_mode="updates") 逐節點執行，

    這樣才能記錄
    log_agent_execution（每個 Agent 執行一次）與 log_feedback（每次反饋迴圈）。
    graph.invoke() 只會回傳最終 state，看不到中間每個節點跑了幾次、
    反饋觸發了幾次，所以改用 stream 逐步累積 state。
    """

    current_state = dict(initial_state)
    previous_feedback_count = 0

    for step in graph.stream(initial_state, stream_mode="updates"):
        for node_name, update in step.items():
            input_size = len(current_state.get("selected_stocks") or current_state.get("candidate_pool") or [])
            current_state = apply_node_update(current_state, update)
            logger.log_agent_execution(node_name, input_size, update)

            feedback_history = current_state.get("feedback_history", [])
            for entry in feedback_history[previous_feedback_count:]:
                logger.log_feedback(entry["from"], entry["to"], entry["iteration"], entry["issue"])
            previous_feedback_count = len(feedback_history)

    return current_state

def _load_pipeline_inputs(date: str, event_log: RunEventLog | None) -> dict:
    """讀 pipeline 要的持倉、候選池、跨天記憶、選股名單與半導體風險狀態。"""

    loader = MarketDataLoader()
    portfolio = loader.load_current_holdings()
    ensure_portfolio_settled_for_plan(portfolio, date)
    candidate_pool = loader.load_candidate_pool()
    historical_return = loader.load_historical_return()
    active_etf_holdings = loader.load_active_etf_holdings()
    memory = load_memory_store()
    memory_inputs = memory_to_pipeline_inputs(memory)
    layer3_codes = load_layer3_final_selection()["selected_codes"]
    selection_events = collect_selection_change_events(memory["portfolio"].get("layer3_codes"), layer3_codes)
    for event in selection_events:
        print(f"⚠️ {event['message']}")
    if event_log is not None:
        event_log.record_all(selection_events)
    risk_off_evaluation = evaluate_semiconductor_risk_off(date, memory_inputs["risk_off_state"])
    return {
        "portfolio": portfolio,
        "candidate_pool": candidate_pool,
        "historical_return": historical_return,
        "active_etf_holdings": active_etf_holdings,
        "memory": memory,
        "memory_inputs": memory_inputs,
        "layer3_codes": layer3_codes,
        "risk_off_evaluation": risk_off_evaluation,
    }


def _build_initial_state(date: str, inputs: dict) -> dict:
    portfolio = inputs["portfolio"]
    memory_inputs = inputs["memory_inputs"]
    risk_off_evaluation = inputs["risk_off_evaluation"]
    return create_initial_state(
        date=date,
        account_value=portfolio.get("account_value", settings.INITIAL_CAPITAL),
        current_cash=portfolio.get("cash", settings.INITIAL_CAPITAL),
        current_holdings=attach_position_memory(portfolio.get("holdings", {}), inputs["memory"]),
        candidate_pool=inputs["candidate_pool"],
        historical_return=inputs["historical_return"],
        active_etf_holdings=inputs["active_etf_holdings"],
        overage_tracker=memory_inputs["overage_tracker"],
        reentry_cooldown_tracker=memory_inputs["reentry_cooldown_tracker"],
        semiconductor_risk_off={
            "active": risk_off_evaluation["active"],
            "sox_cumulative_return_pct": risk_off_evaluation["sox_cumulative_return_pct"],
            "sox_as_of_date": risk_off_evaluation["sox_as_of_date"],
            "raw_triggered": risk_off_evaluation["raw_triggered"],
        },
        plan_only=True,
    )


def _write_decision_report(final_state: dict, date: str) -> Path:
    reports_dir = reports_dir_for_plan(settings.REPORTS_DIR, date)
    reports_dir.mkdir(parents=True, exist_ok=True)
    report_path = reports_dir / f"decision_report_{date}.txt"
    report_path.write_text(final_state.get("final_report", ""), encoding="utf-8")
    return report_path


def _build_and_write_dplan(
    final_state: dict, run_started_at: str, logger: PipelineLogger, event_log: RunEventLog | None
) -> tuple[str, dict | None]:
    """回傳 (D-Plan路徑, 實際繳交的 D-Plan)；驗證沒過時是 ("", None)。"""

    # 主辦方每個交易日要收一份 D-Plan JSON（見 official_doc/D-Plan_撰寫指南_v4.3.md）。
    # 驗證沒過就不寫檔——不能讓一份會被拒收的檔案（引用斷裂、超賣等）留在
    # reports/ 底下混淆視聽，錯誤記錄下來讓 main() 印出來，不讓整條 pipeline 掛掉
    # （D-Plan 產出失敗不該連累已經算好的持倉回寫）。
    dplan_path = ""
    submitted_dplan = None
    dplan_validation_error = None
    narration_log: dict[str, dict] = {}
    try:
        dplan = build_dplan(final_state, settings.TEAM_ID, run_started_at, narration_log=narration_log)
        validate_dplan(
            dplan,
            final_state["current_holdings"],
            final_state["allocation_plan"],
            final_state["allocation_summary"],
            market_data=final_state["market_data"],
            account_value=final_state["account_value"],
        )
        dplan_path = str(write_dplan(dplan))
        submitted_dplan = dplan
    except DPlanValidationError as exc:
        dplan_validation_error = str(exc)
        logger.log_error("dplan", dplan_validation_error)
    if event_log is not None:
        event_log.record_all(collect_dplan_events(submitted_dplan, dplan_path, dplan_validation_error, narration_log))
    return dplan_path, submitted_dplan


def _save_plan_record(final_state: dict, inputs: dict, date: str, submitted_dplan: dict | None) -> None:
    # 跨天記憶只收 pipeline 最後一次的結果（Compliance 重試會被呼叫好幾次），存成提案；
    # 由 settle.py 依實際成交落定才寫進記憶庫（ADR-0012）。
    active_share_status = final_state.get("compliance_check", {}).get("checks", {}).get("active_share", {}).get("status", "PASS")
    memory_proposal = build_memory_proposal(
        final_state,
        inputs["risk_off_evaluation"]["updated_state"],
        update_active_share_streak(inputs["memory_inputs"]["active_share_streak"], active_share_status, date),
        inputs["layer3_codes"],
    )
    final_state["memory_proposal"] = memory_proposal

    # settle.py 照實際繳交的委託結算；D-Plan 沒寫出來就記成沒有委託
    plan_record = build_plan_record(final_state, inputs["portfolio"].get("date", ""), submitted_dplan)
    save_plan_record({**plan_record, "memory_proposal": memory_proposal})


def run_pipeline(date: str, event_log: RunEventLog | None = None) -> tuple[dict, str, str, str]:
    """執行一次完整 pipeline，回傳 (最終 state, 日誌路徑, 報告書路徑, D-Plan路徑)。

    D-Plan路徑：驗證沒過（或 TEAM_ID 沒設定）時是空字串，不代表 pipeline 本身失敗。

    只寫 D-Plan、留計畫紀錄給 settle.py，價格一律用前日收盤價，執行前要求
    持倉已結算到前一個交易日。

    event_log：main() 傳入時，把決策流程與 D-Plan 的異常寫進每晚的事件檔（#21）。
    """

    run_started_at = now_taipei_iso()
    logger = PipelineLogger(date)
    logger.log_pipeline_start(date)

    inputs = _load_pipeline_inputs(date, event_log)
    initial_state = _build_initial_state(date, inputs)

    graph = build_orchestrator()
    final_state = _run_and_log_each_step(graph, initial_state, logger)

    for error in final_state.get("errors", []):
        logger.log_error("pipeline", error)
    if event_log is not None:
        event_log.record_all(collect_pipeline_events(final_state))

    final_decision_status = final_state.get("final_decision", {}).get("final_decision", {}).get(
        "status", "UNKNOWN"
    )

    report_path = _write_decision_report(final_state, date)
    dplan_path, submitted_dplan = _build_and_write_dplan(final_state, run_started_at, logger, event_log)
    _save_plan_record(final_state, inputs, date, submitted_dplan)

    logger.log_final_decision(final_decision_status, str(report_path))
    log_path = logger.save_daily_log(date)

    return final_state, log_path, str(report_path), dplan_path


def main() -> int:
    args = parse_args()
    event_log = RunEventLog(work_date_for_plan(args.date), "main.py")
    event_log.run_start({"date": args.date, "mode": args.mode, "test_mode": settings.TEST_MODE})
    if settings.TEST_MODE != (args.mode == MODE_TEST):
        event_log.record(make_event(STAGE_PREMARKET, FATAL, "MODE_MISMATCH", f"--mode {args.mode} 跟目前的 TEST_MODE 設定不符，不執行"))
        print(f"[main.py] --mode {args.mode} 沒生效（TEST_MODE={settings.TEST_MODE}），請直接用 python main.py --mode 執行", file=sys.stderr)
        event_log.run_end(1)
        return 1
    print(f"模式：{args.mode}｜選股名單：{settings.LAYER3_FINAL_SELECTION_PATH}｜開賽日：{settings.COMPETITION_START}")
    exit_code = run_main(args, event_log)
    event_log.run_end(exit_code)
    return exit_code


def run_main(args: argparse.Namespace, event_log: RunEventLog) -> int:
    if not _check_trading_day(args, event_log):
        return 1

    _refresh_active_etf_holdings(event_log)

    try:
        final_state, log_path, report_path, dplan_path = run_pipeline(args.date, event_log=event_log)
    except Exception as exc:  # noqa: BLE001 - 入口點統一攔截，避免整個程式無說明地崩潰
        event_log.record(
            make_event(STAGE_PREMARKET, FATAL, "PIPELINE_FAILED", f"Pipeline 執行失敗：{exc}", {"exception": type(exc).__name__})
        )
        print(f"[main.py] Pipeline 執行失敗：{exc}", file=sys.stderr)
        return 1

    _print_run_summary(args, final_state, log_path, report_path, dplan_path, event_log)
    _update_cross_day_trackers(args, final_state, dplan_path, report_path, event_log)
    return 0


def _check_trading_day(args: argparse.Namespace, event_log: RunEventLog) -> bool:
    """週末、休市日回傳 False 並記 FATAL；加了 --allow-non-trading-day 就放行。"""

    if is_weekend(args.date) and not args.allow_non_trading_day:
        event_log.record(make_event(STAGE_PREMARKET, FATAL, "NOT_TRADING_DAY", f"{args.date} 是週六或週日，不執行"))
        print(f"[main.py] {args.date} 是週六或週日，不是交易日，不執行。", file=sys.stderr)
        print("如果真的要針對這天執行（例如回放歷史情境測試），加上 --allow-non-trading-day。", file=sys.stderr)
        return False

    if is_market_holiday(args.date) and not args.allow_non_trading_day:
        event_log.record(make_event(STAGE_PREMARKET, FATAL, "NOT_TRADING_DAY", f"{args.date} 是休市日，不執行"))
        print(f"[main.py] {args.date} 是台灣證券交易所休市日（國定假日），不執行。", file=sys.stderr)
        print(
            "如果真的要針對這天執行（例如回放歷史情境測試），加上 --allow-non-trading-day。"
            "休市日清單見 config/settings.py 的 TWSE_MARKET_HOLIDAYS，需要手動維護。",
            file=sys.stderr,
        )
        return False

    return True


def _refresh_active_etf_holdings(event_log: RunEventLog) -> None:
    # 每天執行前先自動更新主動型ETF持股資料（見update_active_etf_holdings.py
    # 的模組說明）——失敗（網路問題、網站改版）只印警告、沿用舊資料，不能讓
    # Active Share資料抓不到就連累當天的D-Plan整個繳不出去。
    try:
        update_active_etf_holdings()
    except Exception as exc:  # noqa: BLE001 - 這支只是輔助更新，失敗不能擋住當天主流程
        event_log.record(
            make_event(STAGE_PREMARKET, WARN, "ACTIVE_ETF_UPDATE_FAILED", f"主動型ETF持股更新失敗，沿用現有資料：{exc}")
        )
        print(f"[main.py] 主動型ETF持股更新失敗，沿用現有資料：{exc}", file=sys.stderr)


def _print_run_summary(
    args: argparse.Namespace, final_state: dict, log_path: str, report_path: str, dplan_path: str, event_log: RunEventLog
) -> None:
    status = final_state.get("final_decision", {}).get("final_decision", {}).get("status", "UNKNOWN")
    print(f"日期：{args.date}")
    print(f"最終決策：{status}")
    print(f"日誌：{log_path}")
    print(f"報告書：{report_path}")
    print(f"D-Plan：{dplan_path or '（未產生，詳見日誌——多半是 TEAM_ID 未設定或驗證沒過）'}")
    if dplan_path and fetch_official_holdings(args.date) is None:
        # 沒有 trade_date＝這天的資料包，賣出上限只能用自己的帳本
        event_log.record(
            make_event(
                STAGE_PREMARKET, WARN, "DATAPACK_NOT_IMPORTED",
                f"還沒匯入 trade_date={args.date} 的資料包，賣出股數是用自己的帳本檢查的，繳交前請核對庫存",
            )
        )
        print("⚠️ 還沒匯入這天的資料包，賣出股數是用自己的帳本檢查的，繳交前請下載資料包核對庫存。")
    print(f"T 日收盤後把資料包放進 reports/{args.date}/，再執行：python settle.py --mode {args.mode} --date {args.date}")
    if final_state.get("errors"):
        print(f"執行過程有 {len(final_state['errors'])} 筆錯誤，詳見日誌。")


def _update_cross_day_trackers(
    args: argparse.Namespace, final_state: dict, dplan_path: str, report_path: str, event_log: RunEventLog
) -> None:
    submission_progress = check_submission_progress(args.date)
    print(submission_progress["summary"])

    # 累積3次警告退賽（6項條件合記一組）+ Active Share連續2天退賽（獨立門檻，
    # 見 utils/rules/warning_tracker.py、utils/rules/active_share_streak.py 的模組說明）。
    checks = final_state.get("compliance_check", {}).get("checks", {})

    warning_log = load_warning_log()
    warning_evaluation = evaluate_daily_warning(checks, submitted=bool(dplan_path), date=args.date)
    warning_log = update_warning_log(warning_log, warning_evaluation)
    save_warning_log(warning_log)
    print(check_warning_progress(warning_log)["summary"])

    active_share_progress = check_active_share_streak_progress(final_state["memory_proposal"]["active_share_streak"])
    print(active_share_progress["summary"])
    event_log.record_all(
        collect_tracker_events(submission_progress, check_warning_progress(warning_log), active_share_progress)
    )

    # 這四項是跨天累積的追蹤結果，MetaAgent 產生 decision_report 的當下（run_pipeline
    # 執行期間）還不知道——報告書「## 7. 警告和注意事項」原本
    # 只收Risk Checker/Compliance Checker當天單日的警告，不會有跨天資訊。這裡另外
    # 加一節附加在報告書最後，不然這些追蹤結果只印在終端機、跑完這次就消失了，
    # 之後想回頭查某一天的警告紀錄會查不到。
    cross_day_section = "\n\n## 9. 跨日合規追蹤狀態\n" + "\n".join(
        f"- {line}"
        for line in [
            submission_progress["summary"],
            check_warning_progress(warning_log)["summary"],
            active_share_progress["summary"],
        ]
    )
    with open(report_path, "a", encoding="utf-8") as f:
        f.write(cross_day_section)


if __name__ == "__main__":
    raise SystemExit(main())
