"""
Layer1排雷效果驗證（2026-09-27）

layer1_backtest.py 測的是「Layer1篩完之後，短期報酬贏不贏隨機」，但Layer1的
設計目的本來就是風控（排除基本面地雷股），不是報酬引擎，拿短期報酬去驗證問
錯了問題。這裡改測Layer1真正該回答的問題：「Layer1沒通過的股票，是不是真的
比較容易在接下來的窗口踩雷（大跌/跌停）？」

雷股定義兩種：
1. big_drawdown：窗口累計跌幅 <= -10%
2. hit_limit_down：窗口期間至少一天單日跌幅 <= -9.5%（不是只看頭尾報酬，
   抓過程中的暴跌，即使之後有反彈也算踩過雷）

驗證邏輯：同一期裡，比較「Layer1通過組」vs「Layer1沒通過組」的踩雷比例。

用法：
    python3 stock_selection/layer1_landmine_test.py
"""

import csv
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from stock_selection.data_sources import fetch_monthly_revenue_for_period, fetch_twse_margin_balance_as_of  # noqa: E402
from stock_selection.layer1_backtest import evaluate_layer1_as_of  # noqa: E402
from stock_selection.layer2_backtest import (  # noqa: E402
    HISTORY_BUFFER_DAYS,
    SELECTION_DATES,
    _available_revenue_month,
    _fetch_price_history,
    _forward_end_date,
    _iso_from_ordinal,
)
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

BIG_DRAWDOWN_THRESHOLD = -0.10
SINGLE_DAY_LIMIT_DOWN_THRESHOLD = -0.095


def compute_landmine_flags(price_history, selection_date: str, forward_end_date: str) -> dict | None:
    start = date_cls.fromisoformat(selection_date)
    end = date_cls.fromisoformat(forward_end_date)
    index_dates = price_history.index.date
    window = price_history[(index_dates >= start) & (index_dates <= end)]
    if len(window) < 2:
        return None

    closes = window["Close"].tolist()
    forward_return = closes[-1] / closes[0] - 1.0 if closes[0] > 0 else None
    if forward_return is None:
        return None

    hit_limit_down = False
    for prev, curr in zip(closes, closes[1:]):
        if prev <= 0:
            continue
        if (curr - prev) / prev <= SINGLE_DAY_LIMIT_DOWN_THRESHOLD:
            hit_limit_down = True
            break

    return {
        "forward_return": forward_return,
        "big_drawdown": forward_return <= BIG_DRAWDOWN_THRESHOLD,
        "hit_limit_down": hit_limit_down,
    }


def main() -> None:
    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
    sector_by_code = {row["stock_code"]: row.get("sector_main", "") for row in universe_rows}
    official_universe = load_official_stock_universe()

    all_trading_days = list_trading_days("2026-01-01", "2026-09-24")
    earliest_selection = min(SELECTION_DATES)
    latest_forward_end = max(_forward_end_date(d, all_trading_days) or d for d in SELECTION_DATES)
    fetch_start = _iso_from_ordinal(date_cls.fromisoformat(earliest_selection).toordinal() - HISTORY_BUFFER_DAYS)

    print(f"抓取 {len(universe_codes)} 檔股票完整歷史股價...")
    price_histories = {
        code: _fetch_price_history(code, official_universe, fetch_start, latest_forward_end)
        for code in universe_codes
    }

    total_pass = {"count": 0, "big_drawdown": 0, "hit_limit_down": 0}
    total_fail = {"count": 0, "big_drawdown": 0, "hit_limit_down": 0}

    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"\n=== T={selection_date} ===")

        margin_by_code = fetch_twse_margin_balance_as_of(selection_date)
        as_of = date_cls.fromisoformat(selection_date)
        current_year_roc, current_month = _available_revenue_month(as_of)
        revenue_twse = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上市")
        revenue_otc = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上櫃")

        episode_pass = {"count": 0, "big_drawdown": 0, "hit_limit_down": 0}
        episode_fail = {"count": 0, "big_drawdown": 0, "hit_limit_down": 0}

        for code in universe_codes:
            history = price_histories.get(code)
            if history is None or history.empty:
                continue

            flags = compute_landmine_flags(history, selection_date, forward_end_date)
            if flags is None:
                continue

            market_type = official_universe.get(code, {}).get("market_type", "上市")
            revenue_current = (revenue_twse if market_type == "上市" else revenue_otc).get(code)
            layer1_result = evaluate_layer1_as_of(
                code, market_type, sector_by_code.get(code, ""), history, selection_date, revenue_current, margin_by_code
            )

            bucket = episode_pass if layer1_result["passed"] else episode_fail
            bucket["count"] += 1
            if flags["big_drawdown"]:
                bucket["big_drawdown"] += 1
            if flags["hit_limit_down"]:
                bucket["hit_limit_down"] += 1

        for key in ("count", "big_drawdown", "hit_limit_down"):
            total_pass[key] += episode_pass[key]
            total_fail[key] += episode_fail[key]

        pass_dd_rate = episode_pass["big_drawdown"] / episode_pass["count"] * 100 if episode_pass["count"] else 0
        fail_dd_rate = episode_fail["big_drawdown"] / episode_fail["count"] * 100 if episode_fail["count"] else 0
        pass_ld_rate = episode_pass["hit_limit_down"] / episode_pass["count"] * 100 if episode_pass["count"] else 0
        fail_ld_rate = episode_fail["hit_limit_down"] / episode_fail["count"] * 100 if episode_fail["count"] else 0

        print(
            f"通過組({episode_pass['count']}檔)：大跌{pass_dd_rate:.1f}%，跌停{pass_ld_rate:.1f}%  |  "
            f"沒通過組({episode_fail['count']}檔)：大跌{fail_dd_rate:.1f}%，跌停{fail_ld_rate:.1f}%"
        )

    print("\n" + "=" * 60)
    print("彙整6期：")
    pass_dd_rate = total_pass["big_drawdown"] / total_pass["count"] * 100 if total_pass["count"] else 0
    fail_dd_rate = total_fail["big_drawdown"] / total_fail["count"] * 100 if total_fail["count"] else 0
    pass_ld_rate = total_pass["hit_limit_down"] / total_pass["count"] * 100 if total_pass["count"] else 0
    fail_ld_rate = total_fail["hit_limit_down"] / total_fail["count"] * 100 if total_fail["count"] else 0

    print(f"Layer1通過組（共{total_pass['count']}檔次）：窗口大跌超過10%比例 {pass_dd_rate:.1f}%，單日跌停比例 {pass_ld_rate:.1f}%")
    print(f"Layer1沒通過組（共{total_fail['count']}檔次）：窗口大跌超過10%比例 {fail_dd_rate:.1f}%，單日跌停比例 {fail_ld_rate:.1f}%")


if __name__ == "__main__":
    main()
