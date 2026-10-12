"""
T 日收盤後結算 - 每日執行（main.py 之後、隔天 main.py 之前）

正式時程分兩段（見 utils/portfolio_writer.py 模組說明）：
    T-1 晚上～T 開盤前：python main.py --date T     寫 D-Plan、留計畫紀錄
    T 收盤後：          python settle.py --date T   用 T 日均價結算、回寫持倉

所以每天晚上的順序是：先 settle.py 結算今天，再 main.py 寫明天的 D-Plan。

用法：
    python settle.py --date 2026-10-27
    python settle.py                      # 不給 --date 時，預設用今天日期
"""

import argparse
import sys
from datetime import date as date_cls

from config import settings
from utils.market_data import MarketDataLoader
from utils.portfolio_writer import (
    PortfolioAlreadyRolledForwardError,
    ensure_not_already_settled,
    settle_positions,
    write_current_portfolio,
)
from utils.settlement import (
    SUBMITTED_ORDERS,
    SettlementError,
    build_target_plan_from_orders,
    fetch_settlement_prices,
    load_plan_record,
)
from utils.trading_calendar import is_trading_day


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="T 日收盤後結算，回寫持倉")
    parser.add_argument("--date", default=date_cls.today().isoformat(), help="結算的交易日 YYYY-MM-DD（預設今天）")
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


def settle(date: str, force: bool = False) -> dict:
    record = load_plan_record(date)
    ensure_portfolio_matches_plan(record, date)
    ensure_not_already_settled(date, force)

    old_holdings = record["current_holdings"]
    target_plan = build_target_plan_from_orders(old_holdings, record["orders"])
    codes = sorted(set(old_holdings) | set(target_plan))
    settlement_prices, warnings = fetch_settlement_prices(date, codes, record["reference_closes"])

    new_holdings, new_cash, new_account_value, unfilled_codes = settle_positions(
        old_holdings, record["current_cash"], target_plan, SUBMITTED_ORDERS, record["signal_analysis"], settlement_prices
    )
    closing_prices = {code: prices["close"] for code, prices in settlement_prices.items()}
    snapshot = write_current_portfolio(date, new_holdings, new_cash, new_account_value, closing_prices)
    return {
        "snapshot": snapshot,
        "dplan_submitted": record["dplan_submitted"],
        "order_count": len(record["orders"]),
        "unfilled_codes": unfilled_codes,
        "warnings": warnings,
    }


def main() -> int:
    args = parse_args()
    if not is_trading_day(args.date) and not args.allow_non_trading_day:
        print(f"[settle.py] {args.date} 不是交易日，不結算。", file=sys.stderr)
        return 1

    try:
        result = settle(args.date, force=args.force_rollover)
    except (SettlementError, PortfolioAlreadyRolledForwardError) as exc:
        print(f"[settle.py] {exc}", file=sys.stderr)
        return 1

    snapshot = result["snapshot"]
    cash_ratio = snapshot["cash"] / snapshot["account_value"] if snapshot["account_value"] else 0.0
    print(f"結算日期：{args.date}")
    if not result["dplan_submitted"]:
        print("⚠️ 這天沒有寫出 D-Plan（驗證沒過），視為沒有任何委託，持股不變。")
    print(f"委託 {result['order_count']} 筆，未成交 {len(result['unfilled_codes'])} 筆：{result['unfilled_codes'] or '無'}")
    print(f"持股 {len(snapshot['holdings'])} 檔，現金 {snapshot['cash']:,.0f}，淨值 {snapshot['account_value']:,.0f}")
    print(f"現金比例 {cash_ratio:.2%}（官方上限 {settings.CASH_RATIO_MAX:.0%}）")
    for warning in result["warnings"]:
        print(f"⚠️ {warning}")
    print("帳本是依官方規則自行模擬的結果；主辦方結算若有出入，以主辦方為準。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
