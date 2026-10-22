"""
T 日收盤後結算 - 每日執行（main.py 之後、隔天 main.py 之前）

正式時程分兩段（見 utils/settle/portfolio_writer.py 模組說明）：
    T-1 晚上～T 開盤前：python main.py --date T            寫 D-Plan、留計畫紀錄
    T 收盤後：
        正式：下載資料包 → python settle.py --datapack <檔案>   以主辦方結算為準回寫持倉
        練習：python settle.py --date T                         自己模擬結算 → 產生模擬資料包 → 匯入

所以每天晚上的順序是：先 settle.py 結算今天，再 main.py 寫明天的 D-Plan。
兩種模式最後都走 import_datapack()——練習每天都在演練正式的匯入流程。
資料包規格見 official_doc/DataPack_規格書_v4.3.md、utils/data/datapack.py。

用法：
    TEST_MODE=true python settle.py --date 2026-10-13
    python settle.py --datapack reports/<作業日>/<資料包檔名>.json   （下載後放今晚的作業日資料夾，跟 D-Plan 一起）
"""

import argparse
import json
import sys
from datetime import date as date_cls

from config import settings
from utils.data.datapack import (
    OUTCOME_NONE,
    OUTCOME_VOIDED,
    DataPackError,
    archive_datapack,
    aux_holdings_matching_pack,
    build_mock_datapack,
    describe_prev_day_orders,
    load_datapack,
    merge_into_portfolio,
    reconcile,
    settled_date_of,
    validate_datapack,
)
from utils.runtime.logger import RunEventLog
from utils.data.market_data import MarketDataLoader
from utils.settle.memory_store import attach_position_memory, commit_memory, load_memory_store, save_memory_store, split_position_memory
from utils.settle.portfolio_writer import (
    PortfolioAlreadyRolledForwardError,
    ensure_not_already_settled,
    settle_positions,
    write_current_portfolio,
)
from utils.runtime.run_events import FATAL, STAGE_SETTLE, collect_settlement_events, make_event
from utils.settle.settlement import (
    SUBMITTED_ORDERS,
    SettlementError,
    build_target_plan_from_orders,
    fetch_settlement_prices,
    load_plan_record,
    plan_record_path,
)
from utils.runtime.trading_calendar import is_trading_day, next_trading_day
from utils.rules.warning_tracker import load_warning_log


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T 日收盤後結算，回寫持倉")
    parser.add_argument("--date", default=date_cls.today().isoformat(), help="練習模式：結算的交易日 YYYY-MM-DD（預設今天）")
    parser.add_argument("--datapack", help="正式模式：主辦方資料包 JSON 檔路徑（後台「文件繳交」頁下載）")
    parser.add_argument(
        "--force-rollover",
        action="store_true",
        help="這天已經結算過時強制重算（結算一律從計畫紀錄裡的盤前持倉算起，重跑不會疊加交易）",
    )
    parser.add_argument("--allow-non-trading-day", action="store_true", help="允許針對非交易日執行（只有測試用）")
    return parser.parse_args()


def ensure_portfolio_matches_plan(record: dict, date: str) -> None:
    """持倉檔要停在「寫 D-Plan 當下」的日期（或已經是 T，代表重跑結算）。

    其他日期代表寫 D-Plan 之後持倉檔被別的流程改過，計畫紀錄裡的盤前持倉
    已經不是持倉檔的延續，硬結算下去兩邊會對不上。
    """

    portfolio_date = MarketDataLoader().load_current_holdings().get("date")
    if portfolio_date not in (record["portfolio_date"], date):
        raise SettlementError(
            f"持倉檔日期是 {portfolio_date}，但 {date} 的 D-Plan 是根據 {record['portfolio_date']} 的持倉寫的，"
            "兩者對不上，請先確認持倉檔是否被其他流程改過。"
        )


def simulate_settlement(
    record: dict,
    date: str,
    outcome: str | None = None,
    excluded_codes: list[str] | tuple = (),
    fallback_closes: dict[str, float] | None = None,
) -> dict:
    """照繳交的委託、用 T 日均價自己模擬結算，不寫檔。

    正式模式依資料包的 prev_day_orders 調整：整批作廢／沒繳交就當沒有委託，
    excluded_codes 當未成交。fallback_closes（資料包的收盤價）給「交易所均價抓不到」
    時退用——正式模式的股數、現金以資料包為準，這裡算的只是成本價等輔助欄位。
    """

    orders = [] if outcome in (OUTCOME_VOIDED, OUTCOME_NONE) else record["orders"]
    orders = [order for order in orders if order["ticker"] not in set(excluded_codes)]
    # 委託被作廢或排除的股票沒有成交，倉位標籤不能採用這一輪 Strategist 的（同 settle_positions 的未成交處理）
    not_executed_codes = {order["ticker"] for order in record["orders"]} - {order["ticker"] for order in orders}
    signal_analysis = {code: signal for code, signal in record["signal_analysis"].items() if code not in not_executed_codes}
    old_holdings = record["current_holdings"]
    target_plan = build_target_plan_from_orders(old_holdings, orders)
    codes = sorted(set(old_holdings) | set(target_plan))

    try:
        settlement_prices, warnings = fetch_settlement_prices(date, codes, record["reference_closes"])
    except SettlementError as exc:
        if fallback_closes is None:
            raise
        settlement_prices = {code: {"average_price": fallback_closes.get(code), "close": fallback_closes.get(code)} for code in codes}
        warnings = [f"交易所 T 日均價抓不到，成本價暫用資料包收盤價估算（股數、現金、淨值仍以資料包為準）：{exc}"]

    holdings, cash, nav, unfilled_codes = settle_positions(
        old_holdings, record["current_cash"], target_plan, SUBMITTED_ORDERS, signal_analysis, settlement_prices
    )
    closing_prices = {code: prices["close"] for code, prices in settlement_prices.items() if prices.get("close") is not None}
    return {
        "holdings": holdings,
        "cash": cash,
        "nav": nav,
        "closing_prices": closing_prices,
        "unfilled_codes": unfilled_codes,
        "warnings": warnings,
        "dplan_submitted": record["dplan_submitted"],
        "order_count": len(record["orders"]),
        "pre_trade_holdings": old_holdings,
    }


def _holdings_carried_forward(memory: dict) -> dict:
    """沒有計畫紀錄可模擬（當天沒寫 D-Plan）時，輔助欄位沿用目前持倉與記憶庫的倉位標籤，持有天數 +1。"""

    holdings = attach_position_memory(MarketDataLoader().load_current_holdings().get("holdings", {}), memory)
    return {code: {**h, "holding_days": h.get("holding_days", 0) + 1} for code, h in holdings.items()}


def import_datapack(pack: dict, simulated: dict | None, warnings: list[str], memory_proposal: dict | None = None) -> dict:
    """正式／練習共用：資料包寫回持倉（以資料包為準），列出跟自己模擬的差異，存檔資料包。

    同時依實際成交落定跨天記憶（ADR-0012）：倉位標籤從結算後持股拆進記憶庫，
    持倉檔不再存；memory_proposal 是當天 plan_record 的記憶提案，沒有就沿用前一天。
    """

    settled_date = settled_date_of(pack)
    memory = load_memory_store()
    aux_holdings = (
        aux_holdings_matching_pack(pack, simulated["holdings"], simulated["pre_trade_holdings"])
        if simulated
        else _holdings_carried_forward(memory)
    )
    holdings_with_memory, cash, nav, closing_prices = merge_into_portfolio(pack, aux_holdings)
    holdings, _ = split_position_memory(holdings_with_memory)
    differences = reconcile(pack, simulated["holdings"], simulated["cash"], simulated["nav"]) if simulated else []
    summary = {
        "trade_date": pack["trade_date"],
        "as_of_date": pack["as_of_date"],
        "is_mock": "_NOTE" in pack,
        "missing": pack.get("missing", []),
        "prev_day_orders": pack["prev_day_orders"],
        "compliance": pack["compliance"],
        "receivable_cash": pack["account"].get("receivable_cash", 0.0),
        "aum": pack["account"].get("aum"),
        "differences": differences,
    }
    snapshot = write_current_portfolio(settled_date, holdings, cash, nav, closing_prices, summary)
    save_memory_store(commit_memory(memory, memory_proposal, holdings_with_memory, settled_date))
    archive_datapack(pack)
    return {
        "snapshot": snapshot,
        "pack": pack,
        "differences": differences,
        "warnings": warnings + (simulated["warnings"] if simulated else []),
        "order_count": simulated["order_count"] if simulated else 0,
        "unfilled_codes": simulated["unfilled_codes"] if simulated else [],
    }


def _raw_warning_log() -> list[dict]:
    path = settings.WARNING_LOG_PATH
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def settle_practice(date: str, force: bool = False) -> dict:
    """練習：自己模擬結算 → 照規格產生資料包（trade_date＝下一交易日）→ 走正式匯入流程。"""

    record = load_plan_record(date)
    ensure_portfolio_matches_plan(record, date)
    ensure_not_already_settled(date, force)
    simulated = simulate_settlement(record, date)
    pack = build_mock_datapack(
        as_of_date=date,
        trade_date=next_trading_day(date),
        cash=simulated["cash"],
        holdings=simulated["holdings"],
        closing_prices=simulated["closing_prices"],
        dplan_submitted=simulated["dplan_submitted"],
        unfilled_codes=simulated["unfilled_codes"],
        warning_log=_raw_warning_log(),
        team_id=settings.TEAM_ID,
    )
    return import_datapack(pack, simulated, warnings=[], memory_proposal=record.get("memory_proposal"))


def settle_official(datapack_file: str, force: bool = False) -> dict:
    """正式：匯入主辦方資料包。有當天的計畫紀錄就同時模擬一次，用來補成本價等輔助欄位並對帳。"""

    pack = load_datapack(datapack_file)
    warnings = validate_datapack(pack, settings.TEAM_ID)
    settled_date = settled_date_of(pack)
    ensure_not_already_settled(settled_date, force)

    simulated = None
    memory_proposal = None
    if pack["as_of_date"] and plan_record_path(settled_date).exists():
        record = load_plan_record(settled_date)
        memory_proposal = record.get("memory_proposal")
        ensure_portfolio_matches_plan(record, settled_date)
        prev_day_orders = pack["prev_day_orders"]
        simulated = simulate_settlement(
            record,
            settled_date,
            outcome=prev_day_orders.get("outcome"),
            excluded_codes=prev_day_orders.get("excluded_codes") or [],
            fallback_closes={h["code"]: h["close_price"] for h in pack["holdings"] if h.get("close_price") is not None},
        )
    elif pack["as_of_date"]:
        warnings.append(f"找不到 {settled_date} 的計畫紀錄（那天沒寫 D-Plan？），成本價等輔助欄位沿用前一天，無法對帳")
    return import_datapack(pack, simulated, warnings, memory_proposal)


def print_result(result: dict) -> None:
    snapshot, pack = result["snapshot"], result["pack"]
    cash_ratio = snapshot["cash"] / snapshot["account_value"] if snapshot["account_value"] else 0.0
    source = "練習模擬資料包" if "_NOTE" in pack else "主辦方資料包"
    print(f"結算日期：{snapshot['date']}（{source}，下一個要交的交易日 {pack['trade_date']}）")
    print(describe_prev_day_orders(pack))
    if result["order_count"]:
        print(f"委託 {result['order_count']} 筆，未成交 {len(result['unfilled_codes'])} 筆：{result['unfilled_codes'] or '無'}")
    print(f"持股 {len(snapshot['holdings'])} 檔，現金 {snapshot['cash']:,.0f}，可交易淨值 {snapshot['account_value']:,.0f}")
    print(f"現金比例 {cash_ratio:.2%}（官方上限 {settings.CASH_RATIO_MAX:.0%}）")
    compliance = pack["compliance"]
    print(f"合規：違規 {compliance.get('violations', 0)} 天、異常提示 {compliance.get('notices', 0)} 列")
    if result["differences"]:
        print("⚠️ 跟自己模擬的結算有差異（以資料包為準）：")
        for line in result["differences"]:
            print(f"   - {line}")
    for warning in result["warnings"]:
        print(f"⚠️ {warning}")
    print(f"接著寫 D-Plan：python main.py --date {pack['trade_date']}")


def own_warning_count(settled_date: str) -> int:
    """自己記的正賽警告天數（到結算日為止），拿來跟資料包的官方違規天數對帳。"""

    return len([entry for entry in load_warning_log() if entry["date"] <= settled_date])


def work_date_for_settlement(args: argparse.Namespace) -> str:
    """事件檔的作業日＝這次結算的交易日；正式模式從資料包讀，讀不到就先用今天（失敗事件才有地方寫）。"""

    if not args.datapack:
        return args.date
    try:
        return settled_date_of(load_datapack(args.datapack))
    except (DataPackError, KeyError, TypeError, ValueError):
        return date_cls.today().isoformat()


def main() -> int:
    args = parse_args()
    event_log = RunEventLog(work_date_for_settlement(args), "settle.py")
    event_log.run_start({"date": args.date, "datapack": args.datapack, "test_mode": settings.TEST_MODE})
    exit_code = run_settle(args, event_log)
    event_log.run_end(exit_code)
    return exit_code


def run_settle(args: argparse.Namespace, event_log: RunEventLog) -> int:
    try:
        if args.datapack:
            result = settle_official(args.datapack, force=args.force_rollover)
        elif settings.TEST_MODE:
            if not is_trading_day(args.date) and not args.allow_non_trading_day:
                event_log.record(make_event(STAGE_SETTLE, FATAL, "NOT_TRADING_DAY", f"{args.date} 不是交易日，不結算"))
                print(f"[settle.py] {args.date} 不是交易日，不結算。", file=sys.stderr)
                return 1
            result = settle_practice(args.date, force=args.force_rollover)
        else:
            event_log.record(make_event(STAGE_SETTLE, FATAL, "DATAPACK_REQUIRED", "正式模式沒有給 --datapack，不結算"))
            print("[settle.py] 正式模式請匯入主辦方資料包：python settle.py --datapack <檔案>", file=sys.stderr)
            return 1
    except (SettlementError, PortfolioAlreadyRolledForwardError, DataPackError) as exc:
        event_log.record(
            make_event(STAGE_SETTLE, FATAL, "SETTLE_FAILED", f"結算失敗：{exc}", {"exception": type(exc).__name__})
        )
        print(f"[settle.py] {exc}", file=sys.stderr)
        return 1

    event_log.record_all(collect_settlement_events(result, own_warning_count(result["snapshot"]["date"])))
    print_result(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
