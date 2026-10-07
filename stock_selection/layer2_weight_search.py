"""
Layer2三因子權重網格搜索（2026-09-27）

背景：layer2_backtest.py 用固定的官方權重（動能40/法人籌碼30/營收加速度30）
測完6期歷史回測後，拆解發現動能因子單獨表現明顯拖累（平均百分位28.8%，
低於隨機基準），法人籌碼（65.4%）跟營收加速度（70.0%）單獨表現都不錯。這裡
測幾組不同權重組合，看調降動能權重、拉高另外兩個因子權重，能不能讓「綜合
分數」的表現顯著改善。

重用 layer2_backtest.py 的 collect_episode_raw_data()——三因子的原始分數跟
前瞻報酬率只抓一次，不同權重組合只是重新正規化+加權，不用重打任何API。

用法：
    python3 stock_selection/layer2_weight_search.py
"""

import csv
import random
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from stock_selection.layer2_backtest import (  # noqa: E402
    BENCHMARK_TICKER,
    FORWARD_TRADING_DAYS,
    HISTORY_BUFFER_DAYS,
    N_SIMULATIONS,
    SELECTION_DATES,
    TOP_N,
    _fetch_price_history,
    _forward_end_date,
    _forward_return,
    _iso_from_ordinal,
    collect_episode_raw_data,
    equal_weighted_return,
    percentile_rank,
)
from stock_selection.layer2_filter import (  # noqa: E402
    INSTITUTIONAL_MAX_SCORE,
    MOMENTUM_MAX_SCORE,
    REVENUE_ACCELERATION_MAX_SCORE,
)
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402

WEIGHT_COMBOS = [
    {"name": "40/30/30(基準)", "momentum": 40, "institutional": 30, "revenue": 30},
    {"name": "30/35/35", "momentum": 30, "institutional": 35, "revenue": 35},
    {"name": "20/40/40", "momentum": 20, "institutional": 40, "revenue": 40},
    {"name": "10/45/45", "momentum": 10, "institutional": 45, "revenue": 45},
    {"name": "0/50/50", "momentum": 0, "institutional": 50, "revenue": 50},
    {"name": "20/20/60", "momentum": 20, "institutional": 20, "revenue": 60},
    {"name": "10/20/70", "momentum": 10, "institutional": 20, "revenue": 70},
    {"name": "0/30/70", "momentum": 0, "institutional": 30, "revenue": 70},
]


def weighted_score(stock_data: dict, weights: dict) -> float:
    """依指定權重，把三因子原始分數重新正規化+加權成0-100分。

    缺資料的因子不計入分母（跟 compute_layer2_score() 的既有邏輯一致），
    不會因為缺資料被變相扣分。
    """

    total = 0.0
    total_weight = 0.0
    if stock_data["momentum_available"]:
        total += (stock_data["momentum_score"] / MOMENTUM_MAX_SCORE) * weights["momentum"]
        total_weight += weights["momentum"]
    if stock_data["institutional_available"]:
        total += (stock_data["institutional_score"] / INSTITUTIONAL_MAX_SCORE) * weights["institutional"]
        total_weight += weights["institutional"]
    if stock_data["revenue_available"]:
        total += (stock_data["revenue_score"] / REVENUE_ACCELERATION_MAX_SCORE) * weights["revenue"]
        total_weight += weights["revenue"]
    return (total / total_weight * 100) if total_weight > 0 else 0.0


def rank_and_test(
    scores: dict[str, float], forward_returns: dict[str, float], universe_codes: list[str], seed_key: str
) -> dict | None:
    ranked_codes = sorted(scores, key=lambda c: scores[c], reverse=True)
    top_codes = ranked_codes[:TOP_N]

    real_return = equal_weighted_return(top_codes, forward_returns)
    if real_return is None:
        return None

    random.seed(hash(seed_key) % (2**32))
    pool = [c for c in universe_codes if c in forward_returns]
    simulated_returns = []
    for _ in range(N_SIMULATIONS):
        sample = random.sample(pool, min(TOP_N, len(pool)))
        r = equal_weighted_return(sample, forward_returns)
        if r is not None:
            simulated_returns.append(r)

    rank = percentile_rank(real_return, simulated_returns)
    mean_sim = sum(simulated_returns) / len(simulated_returns)
    return {"real_return": real_return, "random_mean": mean_sim, "percentile": rank}


def main() -> None:
    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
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

    print("抓取每期三因子原始資料（只抓一次，供所有權重組合重用）...")
    episode_data = {}
    benchmark_returns = {}
    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"  T={selection_date} ...")
        raw = collect_episode_raw_data(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
        episode_data[selection_date] = {"forward_end_date": forward_end_date, **raw}

        as_of = date_cls.fromisoformat(selection_date)
        try:
            bench_history = yf.Ticker(BENCHMARK_TICKER).history(
                start=_iso_from_ordinal(as_of.toordinal() - HISTORY_BUFFER_DAYS),
                end=forward_end_date,
                auto_adjust=False,
            )
            bench_history = bench_history.dropna(subset=["Close"])
            benchmark_returns[selection_date] = _forward_return(bench_history, selection_date, forward_end_date)
        except Exception:  # noqa: BLE001
            benchmark_returns[selection_date] = None

    print("\n" + "=" * 70)
    print("權重組合比較（每組都用同一批6期資料）：\n")
    print(f"{'權重組合':<18}{'平均百分位':<12}{'贏隨機中位數':<14}{'贏0050':<10}")

    summary_rows = []
    for combo in WEIGHT_COMBOS:
        percentiles = []
        wins_vs_random = 0
        wins_vs_benchmark = 0
        valid_episodes = 0
        for selection_date, data in episode_data.items():
            scores = {code: weighted_score(d, combo) for code, d in data["per_stock"].items()}
            result = rank_and_test(scores, data["forward_returns"], universe_codes, f"{selection_date}_{combo['name']}")
            if result is None:
                continue
            valid_episodes += 1
            percentiles.append(result["percentile"])
            if result["percentile"] > 50:
                wins_vs_random += 1
            bench = benchmark_returns.get(selection_date)
            if bench is not None and result["real_return"] > bench:
                wins_vs_benchmark += 1

        avg_percentile = sum(percentiles) / len(percentiles) if percentiles else 0.0
        print(
            f"{combo['name']:<18}{avg_percentile:.1f}%        {wins_vs_random}/{valid_episodes}          "
            f"{wins_vs_benchmark}/{valid_episodes}"
        )
        summary_rows.append(
            {
                "name": combo["name"],
                "avg_percentile": avg_percentile,
                "wins_vs_random": wins_vs_random,
                "wins_vs_benchmark": wins_vs_benchmark,
                "valid_episodes": valid_episodes,
            }
        )

    best = max(summary_rows, key=lambda r: r["avg_percentile"])
    print(f"\n平均百分位最高的組合：{best['name']}（{best['avg_percentile']:.1f}%）")


if __name__ == "__main__":
    main()
