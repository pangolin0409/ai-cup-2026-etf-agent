"""
動能因子重新設計 v2 測試（2026-09-28）

momentum_redesign_test.py（v1：完全捨棄價格動能，只留量能比連續分級）在n=6
表現很好，但補測到n=15後，momentum_decomposition_test.py 發現「純20天報酬」
「純60MA門檻」單獨測其實也有62-63%的水準，v1捨棄它們是根據n=6的雜訊做的
錯誤推論。這裡測v2：**兩者都保留、都用連續分級**，不是二選一，也不用AND邏輯
互相鎖住。

v2動能公式（0-40分）：
    20天報酬連續分級（20分）：
        報酬 > 15%          → 20分
        10% < 報酬 <= 15%   → 15分
        5% < 報酬 <= 10%    → 10分
        0% < 報酬 <= 5%     → 5分
        報酬 <= 0% 或缺資料  → 0分
    量能比連續分級（20分，跟v1同一套）：
        ratio > 2.0          → 20分
        1.6 < ratio <= 2.0   → 15分
        1.2 < ratio <= 1.6   → 10分
        ratio <= 1.2 或缺資料 → 0分
    總分 = 兩者相加，各自獨立給分（不用60MA，跟20天報酬高度相關，重複計分）

三方比較：舊公式（AND邏輯+二元） vs v1（純量能） vs v2（兩者都連續分級）。

用法：
    python3 stock_selection/momentum_redesign_v2_test.py
"""

import csv
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from stock_selection.layer2_backtest import (  # noqa: E402
    BENCHMARK_TICKER,
    HISTORY_BUFFER_DAYS,
    SELECTION_DATES,
    _fetch_price_history,
    _forward_end_date,
    _forward_return,
    _iso_from_ordinal,
    _momentum_inputs_as_of,
    collect_episode_raw_data,
)
from stock_selection.layer2_weight_search import rank_and_test  # noqa: E402
from stock_selection.momentum_redesign_test import new_momentum_score as v1_momentum_score  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402


def v2_momentum_score(return_20d_pct: float | None, volume_ratio_5d: float | None) -> float:
    return_score = 0.0
    if return_20d_pct is not None:
        if return_20d_pct > 15:
            return_score = 20.0
        elif return_20d_pct > 10:
            return_score = 15.0
        elif return_20d_pct > 5:
            return_score = 10.0
        elif return_20d_pct > 0:
            return_score = 5.0

    volume_score = 0.0
    if volume_ratio_5d is not None:
        if volume_ratio_5d > 2.0:
            volume_score = 20.0
        elif volume_ratio_5d > 1.6:
            volume_score = 15.0
        elif volume_ratio_5d > 1.2:
            volume_score = 10.0

    return return_score + volume_score


def combined_score(stock_data: dict, momentum_key: str, momentum_max: float, weights: dict) -> float:
    total = 0.0
    total_weight = 0.0
    if stock_data[momentum_key] is not None:
        total += (stock_data[momentum_key] / momentum_max) * weights["momentum"]
        total_weight += weights["momentum"]
    if stock_data["institutional_available"]:
        total += (stock_data["institutional_score"] / 30) * weights["institutional"]
        total_weight += weights["institutional"]
    if stock_data["revenue_available"]:
        total += (stock_data["revenue_score"] / 30) * weights["revenue"]
        total_weight += weights["revenue"]
    return (total / total_weight * 100) if total_weight > 0 else 0.0


def main() -> None:
    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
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

    weights = {"momentum": 40, "institutional": 30, "revenue": 30}

    percentiles = {"舊公式": [], "v1(純量能)": [], "v2(20天報酬+量能)": []}
    beat_bench = {"舊公式": 0, "v1(純量能)": 0, "v2(20天報酬+量能)": 0}
    valid_episodes = 0

    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"\n=== T={selection_date} ===")

        raw = collect_episode_raw_data(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
        per_stock = raw["per_stock"]
        forward_returns = raw["forward_returns"]

        old_scores = {code: d["combined_score_pct"] for code, d in per_stock.items()}

        v1_data, v2_data = {}, {}
        for code, d in per_stock.items():
            history = price_histories.get(code)
            if history is None or history.empty:
                continue
            momentum_inputs = _momentum_inputs_as_of(history, selection_date)
            v1_data[code] = {**d, "v1_momentum_score": v1_momentum_score(momentum_inputs["volume_ratio_5d"])}
            v2_data[code] = {
                **d,
                "v2_momentum_score": v2_momentum_score(momentum_inputs["return_20d_pct"], momentum_inputs["volume_ratio_5d"]),
            }

        v1_scores = {code: combined_score(d, "v1_momentum_score", 40, weights) for code, d in v1_data.items()}
        v2_scores = {code: combined_score(d, "v2_momentum_score", 40, weights) for code, d in v2_data.items()}

        results = {
            "舊公式": rank_and_test(old_scores, forward_returns, universe_codes, f"{selection_date}_old"),
            "v1(純量能)": rank_and_test(v1_scores, forward_returns, universe_codes, f"{selection_date}_v1"),
            "v2(20天報酬+量能)": rank_and_test(v2_scores, forward_returns, universe_codes, f"{selection_date}_v2"),
        }

        benchmark_return = None
        try:
            as_of = date_cls.fromisoformat(selection_date)
            bench_history = yf.Ticker(BENCHMARK_TICKER).history(
                start=_iso_from_ordinal(as_of.toordinal() - HISTORY_BUFFER_DAYS), end=forward_end_date, auto_adjust=False
            )
            bench_history = bench_history.dropna(subset=["Close"])
            benchmark_return = _forward_return(bench_history, selection_date, forward_end_date)
        except Exception:  # noqa: BLE001
            pass

        if any(r is None for r in results.values()):
            print("資料不足，跳過")
            continue

        valid_episodes += 1
        line = []
        for name, result in results.items():
            percentiles[name].append(result["percentile"])
            if benchmark_return is not None and result["real_return"] > benchmark_return:
                beat_bench[name] += 1
            line.append(f"{name}：{result['real_return']:.2%}({result['percentile']}%)")

        bench_str = f"{benchmark_return:.2%}" if benchmark_return is not None else "N/A"
        print("  |  ".join(line) + f"  |  0050：{bench_str}")

    print("\n" + "=" * 60)
    print(f"彙整 {valid_episodes} 期：")
    print(f"{'版本':<20}{'平均百分位':<12}{'贏0050':<10}")
    for name in percentiles:
        p = percentiles[name]
        avg = sum(p) / len(p) if p else 0.0
        print(f"{name:<20}{avg:.1f}%        {beat_bench[name]}/{valid_episodes}")


if __name__ == "__main__":
    main()
