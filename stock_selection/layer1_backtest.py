"""
Layer1基本面硬濾網歷史回測（2026-09-27）

在 layer2_backtest.py 的6期歷史回測基礎上，加上Layer1的6個條件（成交量、近4季
累計EPS、月營收YoY、融資餘額/市值、連續虧損、近10日跌停），只保留「T當下真的
會通過Layer1」的股票，再用Layer2三因子（官方40/30/30權重）排序、測前瞻報酬——
回答「濾掉基本面地雷股之後，結果會不會比沒濾過好」。

【6個條件在歷史日期T怎麼重建，2026-09-27實測確認】
- 成交量、近10日無跌停：純股價/成交量，完全可重建。
- 近4季累計EPS、未連續虧損3季：用 yfinance get_earnings_dates() 的財報「公告
  日期」篩選只留T之前已公告的季度（不是用「財報所屬季度」去猜），避免用到
  還沒公告的數字。
- 月營收YoY（含景氣循環股的累計營收YoY）：MOPS歷史封存確認有累計營收欄位，
  用法人籌碼/營收加速度那套「公告時間差」邏輯決定該用哪個月份。
- 融資餘額/市值：TWSE融資餘額支援歷史日期查詢（上市股可重建）；上櫃股的TPEx
  端點沒有歷史查詢，這項對上櫃股一律算資料不足；市值沒有直接的歷史API，用
  「現在的股數 x 當時收盤價」近似，股數變動慢，近似誤差可接受。

用法：
    python3 stock_selection/layer1_backtest.py
"""

import csv
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from stock_selection.data_sources import (  # noqa: E402
    LOOKBACK_TRADING_DAYS,
    approximate_market_cap_as_of,
    fetch_monthly_revenue_for_period,
    fetch_quarterly_eps_as_of,
    fetch_twse_margin_balance_as_of,
)
from stock_selection.layer1_filter import evaluate_layer1  # noqa: E402
from stock_selection.layer2_backtest import (  # noqa: E402
    BENCHMARK_TICKER,
    HISTORY_BUFFER_DAYS,
    SELECTION_DATES,
    TOP_N,
    _available_revenue_month,
    _fetch_price_history,
    _forward_end_date,
    _forward_return,
    _iso_from_ordinal,
    _previous_month,
    collect_episode_raw_data,
    equal_weighted_return,
)
from stock_selection.layer2_weight_search import rank_and_test, weighted_score  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402

BASELINE_WEIGHTS = {"name": "40/30/30(基準)", "momentum": 40, "institutional": 30, "revenue": 30}


def evaluate_layer1_as_of(
    code: str,
    market_type: str,
    sector_main: str,
    price_history,
    selection_date: str,
    revenue_current: dict | None,
    margin_by_code: dict,
) -> dict:
    target_date = date_cls.fromisoformat(selection_date)
    index_dates = price_history.index.date
    as_of_history = price_history[index_dates <= target_date]
    if as_of_history.empty:
        return {"passed": False, "reason": "無股價資料"}

    daily_history = [
        {"close": float(row.Close), "shares_traded": float(row.Volume)} for row in as_of_history.itertuples()
    ][-(LOOKBACK_TRADING_DAYS + 1) :]

    quarterly_eps = fetch_quarterly_eps_as_of(code, market_type, selection_date, quarters=8)
    market_cap = approximate_market_cap_as_of(code, market_type, daily_history[-1]["close"] if daily_history else None)
    margin_balance_lots = margin_by_code.get(code) if market_type == "上市" else None

    stock = {"code": code, "name": code, "market_type": market_type, "sector_main": sector_main}
    return evaluate_layer1(
        stock=stock,
        monthly_revenue={
            "yoy_pct": revenue_current["yoy_pct"] if revenue_current else None,
            "cumulative_yoy_pct": revenue_current.get("cumulative_yoy_pct") if revenue_current else None,
        },
        margin_balance_lots=margin_balance_lots,
        daily_history=daily_history,
        fundamentals={"quarterly_eps": quarterly_eps, "market_cap": market_cap},
    )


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

    print(f"抓取 {len(universe_codes)} 檔股票完整歷史股價（{fetch_start} ~ {latest_forward_end}）...")
    price_histories = {
        code: _fetch_price_history(code, official_universe, fetch_start, latest_forward_end)
        for code in universe_codes
    }

    no_layer1_percentiles = []
    with_layer1_percentiles = []
    no_layer1_beat_bench = 0
    with_layer1_beat_bench = 0
    valid_episodes = 0

    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"\n=== T={selection_date} ===")

        raw = collect_episode_raw_data(
            selection_date, forward_end_date, universe_codes, official_universe, price_histories
        )
        per_stock = raw["per_stock"]
        forward_returns = raw["forward_returns"]

        # Layer1需要的額外資料：融資餘額（全市場一次抓）、月營收（跟Layer2共用同一個月份邏輯）
        margin_by_code = fetch_twse_margin_balance_as_of(selection_date)
        as_of = date_cls.fromisoformat(selection_date)
        current_year_roc, current_month = _available_revenue_month(as_of)
        revenue_twse = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上市")
        revenue_otc = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上櫃")

        passed_codes = []
        for code in universe_codes:
            history = price_histories.get(code)
            if history is None or history.empty or code not in per_stock:
                continue
            market_type = official_universe.get(code, {}).get("market_type", "上市")
            revenue_current = (revenue_twse if market_type == "上市" else revenue_otc).get(code)
            result = evaluate_layer1_as_of(
                code,
                market_type,
                sector_by_code.get(code, ""),
                history,
                selection_date,
                revenue_current,
                margin_by_code,
            )
            if result["passed"]:
                passed_codes.append(code)

        print(f"Layer1通過檔數：{len(passed_codes)}/{len(universe_codes)}")

        # 沒套用Layer1（原本的結果，對照組）
        combined_scores_all = {code: d["combined_score_pct"] for code, d in per_stock.items()}
        no_filter_result = rank_and_test(combined_scores_all, forward_returns, universe_codes, f"{selection_date}_nofilter")

        # 套用Layer1濾網後，只在通過的股票裡排序
        filtered_scores = {code: weighted_score(per_stock[code], BASELINE_WEIGHTS) for code in passed_codes if code in per_stock}
        with_filter_result = rank_and_test(filtered_scores, forward_returns, passed_codes, f"{selection_date}_layer1")

        benchmark_return = None
        try:
            bench_history = yf.Ticker(BENCHMARK_TICKER).history(
                start=_iso_from_ordinal(as_of.toordinal() - HISTORY_BUFFER_DAYS),
                end=forward_end_date,
                auto_adjust=False,
            )
            bench_history = bench_history.dropna(subset=["Close"])
            benchmark_return = _forward_return(bench_history, selection_date, forward_end_date)
        except Exception:  # noqa: BLE001
            pass

        if no_filter_result is None or with_filter_result is None:
            print("資料不足，跳過")
            continue

        valid_episodes += 1
        no_layer1_percentiles.append(no_filter_result["percentile"])
        with_layer1_percentiles.append(with_filter_result["percentile"])
        if benchmark_return is not None:
            if no_filter_result["real_return"] > benchmark_return:
                no_layer1_beat_bench += 1
            if with_filter_result["real_return"] > benchmark_return:
                with_layer1_beat_bench += 1

        bench_str = f"{benchmark_return:.2%}" if benchmark_return is not None else "N/A"
        print(
            f"沒套Layer1：報酬{no_filter_result['real_return']:.2%}，百分位{no_filter_result['percentile']}%  |  "
            f"套Layer1：報酬{with_filter_result['real_return']:.2%}，百分位{with_filter_result['percentile']}%  |  "
            f"0050：{bench_str}"
        )

    print("\n" + "=" * 60)
    print(f"彙整 {valid_episodes} 期：")
    if no_layer1_percentiles:
        print(
            f"沒套Layer1：平均百分位 {sum(no_layer1_percentiles)/len(no_layer1_percentiles):.1f}%，"
            f"贏0050 {no_layer1_beat_bench}/{valid_episodes}"
        )
        print(
            f"套用Layer1：平均百分位 {sum(with_layer1_percentiles)/len(with_layer1_percentiles):.1f}%，"
            f"贏0050 {with_layer1_beat_bench}/{valid_episodes}"
        )


if __name__ == "__main__":
    main()
