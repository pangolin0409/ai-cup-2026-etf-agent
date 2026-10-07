"""
動能因子單獨回測（不重疊窗口版本，2026-09-27）

修正 monte_carlo_backtest.py 抓到的循環論證問題：那次測試用「現在真實選股結果」
（用到9/25當時的資料選的）去測「9/8~9/24」的報酬，但Layer2動能因子本來就是
「股價>60MA、近20天報酬>0%」這種看「過去」的條件，測試窗口跟選股用到的資料窗口
幾乎重疊，等於在驗證定義本身，不是在測「預測未來」的能力。

這裡改成：選一個過去的日期 T 當「假選股日」，只用 T 當天(含)以前的股價/成交量
資料計算動能分數（60MA、20天報酬、5日量比——這三個純粹用股價算，不需要法人籌碼
或月營收，可以完全用歷史資料重建，不受「API只能查今天」的限制），選出動能最高的
前N檔，測「T 到 最近一個真實交易日」這段完全在T之後才發生的真實報酬——窗口不重疊，
選股當下看不到測試期間的任何資料。

【已知限制】
1. 只測動能因子（40%權重），不是完整Layer1-3——法人籌碼（TPEx只能查今天，沒有
   歷史查詢）、月營收加速度、Layer3總經AI判斷這幾塊沒辦法回溯到T當時重建，這裡
   刻意先只驗證循環論證疑慮最重的那一塊。
2. 樣本數=1（一個歷史選股事件），跟前一次一樣不能下「策略有效」的統計結論，只是
   證據品質比上次乾淨（不重疊窗口），可以真的當一個有意義的資料點看待。

用法：
    python3 stock_selection/momentum_backtest.py
"""

import csv
import random
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yfinance as yf  # noqa: E402

from config import settings  # noqa: E402
from stock_selection.layer2_filter import (  # noqa: E402
    calculate_ma60,
    calculate_return_20d_pct,
    calculate_volume_ratio_5d,
    score_momentum_factor,
)
from utils.official_universe import load_official_stock_universe  # noqa: E402

SELECTION_DATE = "2026-09-03"  # 假選股日 T：只用這天(含)以前的資料算動能分數
FORWARD_START_DATE = "2026-09-08"  # 報酬窗口起點，跟SELECTION_DATE中間留緩衝（含週末）
FORWARD_END_DATE = "2026-09-24"  # 最近一個真實交易日，見 utils/trading_calendar.py
# 這組日期故意設計成跟 monte_carlo_backtest.py 那次（有洩漏疑慮的版本）用同一段
# 報酬窗口（9/8~9/24），只把「選股用的資料時間點」換成9/3（乾淨、不重疊），其他
# 條件完全一致，才能直接比較「單純换成不洩漏的選股時間點」差多少。
TOP_N = 28  # 跟目前真實Layer3選股檔數一致，方便比較
N_SIMULATIONS = 1000
BENCHMARK_TICKER = "0050.TW"

# 抓寬一點的歷史範圍：60MA要60個交易日+緩衝，往前抓120個「日曆天」肯定夠
HISTORY_BUFFER_DAYS = 150


def _ticker_symbol(code: str, official_universe: dict) -> str:
    market_type = official_universe.get(code, {}).get("market_type", "上市")
    suffix = ".TWO" if market_type == "上櫃" else ".TW"
    return f"{code}{suffix}"


def _fetch_full_history(code: str, official_universe: dict, start: str, end: str):
    ticker_symbol = _ticker_symbol(code, official_universe)
    try:
        history = yf.Ticker(ticker_symbol).history(start=start, end=end, auto_adjust=False)
        return history.dropna(subset=["Close", "Volume"])
    except Exception:  # noqa: BLE001
        return None


def compute_momentum_score_as_of(price_history, selection_date: str) -> dict:
    """只用 selection_date（含）以前的資料，算動能分數——這是避免circularity的關鍵。"""

    target_date = date_cls.fromisoformat(selection_date)
    index_dates = price_history.index.date
    as_of_history = price_history[index_dates <= target_date]
    if as_of_history.empty:
        return {"score": 0, "base_passed": False}

    daily_history = [
        {"close": float(row.Close), "shares_traded": float(row.Volume)}
        for row in as_of_history.itertuples()
    ]

    ma60 = calculate_ma60(daily_history)
    return_20d_pct = calculate_return_20d_pct(daily_history)
    volume_ratio_5d = calculate_volume_ratio_5d(daily_history)
    latest_close = daily_history[-1]["close"] if daily_history else None

    return score_momentum_factor(latest_close, ma60, return_20d_pct, volume_ratio_5d)


def compute_forward_return(price_history, forward_start_date: str, end_date: str) -> float | None:
    """forward_start_date(含)到end_date(含)的報酬率，用窗口內第一筆/最後一筆收盤價。"""

    start = date_cls.fromisoformat(forward_start_date)
    end = date_cls.fromisoformat(end_date)
    index_dates = price_history.index.date
    forward_window = price_history[(index_dates >= start) & (index_dates <= end)]
    if len(forward_window) < 2:
        return None
    start_close = float(forward_window["Close"].iloc[0])
    end_close = float(forward_window["Close"].iloc[-1])
    if start_close <= 0:
        return None
    return (end_close / start_close) - 1.0


def equal_weighted_return(codes: list[str], returns: dict[str, float]) -> float | None:
    available = [returns[c] for c in codes if c in returns]
    if not available:
        return None
    return sum(available) / len(available)


def percentile_rank(value: float, distribution: list[float]) -> float:
    below = sum(1 for x in distribution if x < value)
    return round(100 * below / len(distribution), 1)


def main() -> None:
    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
    official_universe = load_official_stock_universe()

    fetch_start = (date_cls.fromisoformat(SELECTION_DATE).toordinal() - HISTORY_BUFFER_DAYS)
    fetch_start_date = date_cls.fromordinal(fetch_start).isoformat()

    print(f"假選股日 T = {SELECTION_DATE}，報酬窗口 {FORWARD_START_DATE} ~ {FORWARD_END_DATE}（兩段完全不重疊）")
    print(f"抓取 {len(universe_codes)} 檔股票的完整歷史股價中...")

    momentum_scores: dict[str, float] = {}
    forward_returns: dict[str, float] = {}

    for code in universe_codes:
        history = _fetch_full_history(code, official_universe, fetch_start_date, FORWARD_END_DATE)
        if history is None or history.empty:
            continue
        momentum_result = compute_momentum_score_as_of(history, SELECTION_DATE)
        if momentum_result.get("base_passed"):
            momentum_scores[code] = momentum_result["score"]
        forward_return = compute_forward_return(history, FORWARD_START_DATE, FORWARD_END_DATE)
        if forward_return is not None:
            forward_returns[code] = forward_return

    print(f"通過動能基礎門檻(股價>60MA且20天報酬>0)的股票數：{len(momentum_scores)}/{len(universe_codes)}")
    print(f"成功取得前瞻報酬率的股票數：{len(forward_returns)}/{len(universe_codes)}")

    ranked_codes = sorted(momentum_scores, key=lambda c: momentum_scores[c], reverse=True)
    top_codes = ranked_codes[:TOP_N]
    print(f"\n動能排名前{TOP_N}檔：{top_codes}")

    real_return = equal_weighted_return(top_codes, forward_returns)
    print(f"動能前{TOP_N}檔（等權重）前瞻報酬率：{real_return:.4%}" if real_return is not None else "算不出來（資料不足）")

    print(f"\n跑蒙地卡羅模擬（{N_SIMULATIONS}次，每次隨機抽{TOP_N}檔）...")
    random.seed(42)
    pool = [c for c in universe_codes if c in forward_returns]
    simulated_returns = []
    for _ in range(N_SIMULATIONS):
        sample = random.sample(pool, min(TOP_N, len(pool)))
        r = equal_weighted_return(sample, forward_returns)
        if r is not None:
            simulated_returns.append(r)

    mean_sim = sum(simulated_returns) / len(simulated_returns)
    sorted_sim = sorted(simulated_returns)
    median_sim = sorted_sim[len(sorted_sim) // 2]
    min_sim, max_sim = sorted_sim[0], sorted_sim[-1]
    print(f"隨機分布：平均 {mean_sim:.4%}，中位數 {median_sim:.4%}，範圍 [{min_sim:.4%}, {max_sim:.4%}]")

    if real_return is not None:
        rank = percentile_rank(real_return, simulated_returns)
        print(f"動能前{TOP_N}檔贏過隨機分布中的 {rank}% 樣本")

    try:
        bench_history = yf.Ticker(BENCHMARK_TICKER).history(
            start=fetch_start_date, end=FORWARD_END_DATE, auto_adjust=False
        )
        bench_history = bench_history.dropna(subset=["Close"])
        benchmark_return = compute_forward_return(bench_history, FORWARD_START_DATE, FORWARD_END_DATE)
        print(f"0050大盤同期（不重疊窗口）報酬率：{benchmark_return:.4%}" if benchmark_return is not None else "0050資料不足")
    except Exception as exc:  # noqa: BLE001
        print(f"0050查詢失敗：{exc}")

    print("\n分布直方圖（文字版）：")
    bucket_count = 20
    bucket_width = (max_sim - min_sim) / bucket_count if max_sim > min_sim else 1
    buckets = [0] * bucket_count
    for r in simulated_returns:
        idx = min(int((r - min_sim) / bucket_width), bucket_count - 1)
        buckets[idx] += 1
    max_bucket = max(buckets)
    for i, count in enumerate(buckets):
        bucket_start = min_sim + i * bucket_width
        bar = "#" * int(50 * count / max_bucket) if max_bucket else ""
        marker = (
            " <== 動能前N檔"
            if real_return is not None and bucket_start <= real_return < bucket_start + bucket_width
            else ""
        )
        print(f"  {bucket_start:+.2%} | {bar}{marker}")


if __name__ == "__main__":
    main()
