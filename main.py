"""
主入口點 - 每日寫 D-Plan（T-1 晚上～T 開盤前執行）

對應 dev_requirement.txt 第 6.2 節（日誌）、第 8.2 節（定時任務）。

只寫 D-Plan、不回寫持倉：T 開盤前 T 的成交均價還不存在，結算交給 T 收盤後
的 settle.py（見 utils/portfolio_writer.py 模組說明）。每天晚上的順序是
先 settle.py 結算今天，再 main.py 寫明天。

用法：
    python main.py --date 2026-10-27
    python main.py                      # 不給 --date 時，預設用今天日期
"""

import argparse
import sys
from datetime import date as date_cls

from config import settings
from agents.allocator import AllocatorAgent
from agents.selector import SelectorAgent
from orchestrator import build_orchestrator
from utils.active_share_streak import (
    check_active_share_streak_progress,
    load_active_share_streak,
    save_active_share_streak,
    update_active_share_streak,
)
from utils.dplan_writer import DPlanValidationError, build_dplan, now_taipei_iso, validate_dplan, write_dplan
from utils.logger import PipelineLogger
from utils.macro_risk_signals import evaluate_semiconductor_risk_off, load_risk_off_state, save_risk_off_state
from utils.market_data import MarketDataLoader
from utils.portfolio_writer import roll_forward_portfolio
from utils.settlement import build_plan_record, ensure_portfolio_settled_for_plan, save_plan_record
from update_active_etf_holdings import update_active_etf_holdings
from utils.single_stock_overage import load_overage_tracker, save_overage_tracker
from utils.state_manager import create_initial_state
from utils.submission_tracker import check_submission_progress
from utils.trading_calendar import is_market_holiday, is_weekend
from utils.warning_tracker import (
    check_warning_progress,
    evaluate_daily_warning,
    load_warning_log,
    save_warning_log,
    update_warning_log,
)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="台股量化投資 AI Agent 每日決策流程")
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

    這樣才能對應 dev_requirement.txt 第 6.2 節要求的
    log_agent_execution（每個 Agent 執行一次）與 log_feedback（每次反饋迴圈）。
    graph.invoke() 只會回傳最終 state，看不到中間每個節點跑了幾次、
    反饋觸發了幾次，所以改用 stream 逐步累積 state。
    """

    current_state = dict(initial_state)
    previous_feedback_count = 0

    for step in graph.stream(initial_state, stream_mode="updates"):
        for node_name, update in step.items():
            input_size = len(current_state.get("selected_stocks") or current_state.get("candidate_pool") or [])
            current_state.update(update)
            logger.log_agent_execution(node_name, input_size, update)

            feedback_history = current_state.get("feedback_history", [])
            for entry in feedback_history[previous_feedback_count:]:
                logger.log_feedback(entry["from"], entry["to"], entry["iteration"], entry["issue"])
            previous_feedback_count = len(feedback_history)

    return current_state


def run_pipeline(
    date: str,
    force_rollover: bool = False,
    selector_agent: SelectorAgent | None = None,
    allocator_agent: AllocatorAgent | None = None,
    candidate_pool_override: list[dict] | None = None,
    settle_immediately: bool = False,
) -> tuple[dict, str, str, str]:
    """執行一次完整 pipeline，回傳 (最終 state, 日誌路徑, 報告書路徑, D-Plan路徑)。

    D-Plan路徑：驗證沒過（或 TEAM_ID 沒設定）時是空字串，不代表 pipeline 本身失敗。

    settle_immediately：預設 False（正式流程）只寫 D-Plan、留計畫紀錄給
    settle.py，價格一律用前日收盤價，執行前要求持倉已結算到前一個交易日。
    雙軌實驗回放已收盤的日子才傳 True：當場用 T 日均價結算並回寫持倉
    （force_rollover 只在這個模式有作用）。

    selector_agent：預設 None 時走正式的Layer3流程；軌道二B組（見
    run_shadow_b.py）、乾淨雙軌（見 run_dual_track.py）會傳入注入了自訂候選
    來源的 SelectorAgent。

    allocator_agent：預設 None 時讀真實的layer2_candidates.csv當配置權重
    來源；乾淨雙軌需要一併注入自己重建的Layer2分數來源，不然候選股大部分
    會因為「查無Layer2分數」被配0%權重、建不了倉（見
    agents/allocator.py AllocatorAgent.__init__ 的說明）。

    candidate_pool_override：預設 None 時讀 data/candidate_pool.json（真實
    候選池）。軌道二乾淨雙軌用自己重建的候選名單，如果不覆蓋這個參數，
    load_market_data_node() 只會抓到「今天真實候選池」的市場數據，重建出來
    的候選股如果不在那份清單裡就會查無資料被排除——見run_dual_track.py的
    說明。
    """

    run_started_at = now_taipei_iso()
    logger = PipelineLogger(date)
    logger.log_pipeline_start(date)

    loader = MarketDataLoader()
    portfolio = loader.load_current_holdings()
    if not settle_immediately:
        ensure_portfolio_settled_for_plan(portfolio, date)
    candidate_pool = candidate_pool_override if candidate_pool_override is not None else loader.load_candidate_pool()
    historical_return = loader.load_historical_return()
    active_etf_holdings = loader.load_active_etf_holdings()
    overage_tracker = load_overage_tracker()

    risk_off_state = load_risk_off_state()
    risk_off_evaluation = evaluate_semiconductor_risk_off(date, risk_off_state)

    initial_state = create_initial_state(
        date=date,
        account_value=portfolio.get("account_value", settings.INITIAL_CAPITAL),
        current_cash=portfolio.get("cash", settings.INITIAL_CAPITAL),
        current_holdings=portfolio.get("holdings", {}),
        candidate_pool=candidate_pool,
        historical_return=historical_return,
        active_etf_holdings=active_etf_holdings,
        overage_tracker=overage_tracker,
        semiconductor_risk_off={
            "active": risk_off_evaluation["active"],
            "sox_cumulative_return_pct": risk_off_evaluation["sox_cumulative_return_pct"],
            "sox_as_of_date": risk_off_evaluation["sox_as_of_date"],
            "raw_triggered": risk_off_evaluation["raw_triggered"],
        },
        plan_only=not settle_immediately,
    )

    graph = build_orchestrator(selector_agent, allocator_agent)
    final_state = _run_and_log_each_step(graph, initial_state, logger)

    for error in final_state.get("errors", []):
        logger.log_error("pipeline", error)

    final_decision_status = final_state.get("final_decision", {}).get("final_decision", {}).get(
        "status", "UNKNOWN"
    )

    settings.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    report_path = settings.REPORTS_DIR / f"decision_report_{date}.txt"
    report_path.write_text(final_state.get("final_report", ""), encoding="utf-8")

    # 主辦方每個交易日要收一份 D-Plan JSON（見 official_doc/D-Plan_撰寫指南_v4.2.md）。
    # 驗證沒過就不寫檔——不能讓一份會被拒收的檔案（引用斷裂、超賣等）留在
    # reports/ 底下混淆視聽，錯誤記錄下來讓 main() 印出來，不讓整條 pipeline 掛掉
    # （D-Plan 產出失敗不該連累已經算好的持倉回寫）。
    dplan_path = ""
    submitted_dplan = None
    try:
        dplan = build_dplan(final_state, settings.TEAM_ID, run_started_at)
        validate_dplan(
            dplan, final_state["current_holdings"], final_state["allocation_plan"], final_state["allocation_summary"]
        )
        dplan_path = str(write_dplan(dplan))
        submitted_dplan = dplan
    except DPlanValidationError as exc:
        logger.log_error("dplan", str(exc))

    if settle_immediately:
        roll_forward_portfolio(final_state, force=force_rollover)
    else:
        # settle.py 照實際繳交的委託結算；D-Plan 沒寫出來就記成沒有委託
        save_plan_record(build_plan_record(final_state, portfolio.get("date", ""), submitted_dplan))

    # 單股超限5天寬限期的追蹤狀態，統一在這裡（pipeline真正跑完一次之後）才寫回硬碟，
    # 不在 compliance_checker.py 裡面寫——同一天可能因為重試被呼叫好幾次，只有最後
    # 真正的執行結果才該落地。
    save_overage_tracker(final_state.get("overage_tracker", overage_tracker))
    save_risk_off_state(risk_off_evaluation["updated_state"])

    logger.log_final_decision(final_decision_status, str(report_path))
    log_path = logger.save_daily_log(date)

    return final_state, log_path, str(report_path), dplan_path


def main() -> int:
    args = parse_args()

    if is_weekend(args.date) and not args.allow_non_trading_day:
        print(f"[main.py] {args.date} 是週六或週日，不是交易日，不執行。", file=sys.stderr)
        print("如果真的要針對這天執行（例如回放歷史情境測試），加上 --allow-non-trading-day。", file=sys.stderr)
        return 1

    if is_market_holiday(args.date) and not args.allow_non_trading_day:
        print(f"[main.py] {args.date} 是台灣證券交易所休市日（國定假日），不執行。", file=sys.stderr)
        print(
            "如果真的要針對這天執行（例如回放歷史情境測試），加上 --allow-non-trading-day。"
            "休市日清單見 config/settings.py 的 TWSE_MARKET_HOLIDAYS，需要手動維護。",
            file=sys.stderr,
        )
        return 1

    # 每天執行前先自動更新主動型ETF持股資料（見update_active_etf_holdings.py
    # 的模組說明）——失敗（網路問題、網站改版）只印警告、沿用舊資料，不能讓
    # Active Share資料抓不到就連累當天的D-Plan整個繳不出去。
    try:
        update_active_etf_holdings()
    except Exception as exc:  # noqa: BLE001 - 這支只是輔助更新，失敗不能擋住當天主流程
        print(f"[main.py] 主動型ETF持股更新失敗，沿用現有資料：{exc}", file=sys.stderr)

    try:
        final_state, log_path, report_path, dplan_path = run_pipeline(args.date)
    except Exception as exc:  # noqa: BLE001 - 入口點統一攔截，避免整個程式無說明地崩潰
        print(f"[main.py] Pipeline 執行失敗：{exc}", file=sys.stderr)
        return 1

    status = final_state.get("final_decision", {}).get("final_decision", {}).get("status", "UNKNOWN")
    print(f"日期：{args.date}")
    print(f"最終決策：{status}")
    print(f"日誌：{log_path}")
    print(f"報告書：{report_path}")
    print(f"D-Plan：{dplan_path or '（未產生，詳見日誌——多半是 TEAM_ID 未設定或驗證沒過）'}")
    if dplan_path:
        # 官方不提供持股查詢 API，超賣檢查只能用內部帳本，系統結算可能跟帳本對不上
        print("⚠️ 繳交前請到參賽者後台「庫存明細」核對每筆賣出股數，避免超賣（C13 整份拒收）。")
    print(f"T 日收盤後請執行：python settle.py --date {args.date}")
    if final_state.get("errors"):
        print(f"執行過程有 {len(final_state['errors'])} 筆錯誤，詳見日誌。")

    submission_progress = check_submission_progress(args.date)
    print(submission_progress["summary"])

    # 累積3次警告退賽（6項條件合記一組）+ Active Share連續2天退賽（獨立門檻，
    # 見 utils/warning_tracker.py、utils/active_share_streak.py 的模組說明）。
    checks = final_state.get("compliance_check", {}).get("checks", {})

    warning_log = load_warning_log()
    warning_evaluation = evaluate_daily_warning(checks, submitted=bool(dplan_path), date=args.date)
    warning_log = update_warning_log(warning_log, warning_evaluation)
    save_warning_log(warning_log)
    print(check_warning_progress(warning_log)["summary"])

    active_share_streak = load_active_share_streak()
    active_share_streak = update_active_share_streak(
        active_share_streak, checks.get("active_share", {}).get("status", "PASS"), args.date
    )
    save_active_share_streak(active_share_streak)
    active_share_progress = check_active_share_streak_progress(active_share_streak)
    print(active_share_progress["summary"])

    # 這四項是跨天累積的追蹤結果，MetaAgent 產生 decision_report 的當下（run_pipeline
    # 執行期間）還不知道——dev_requirement.txt 6.3節「## 7. 警告和注意事項」原本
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

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
