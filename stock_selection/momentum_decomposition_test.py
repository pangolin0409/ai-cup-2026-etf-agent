"""
動能因子內部拆解（2026-09-27）

layer2_backtest.py 測出動能因子（60MA門檻+20天報酬門檻+量能加分，AND邏輯、
沒同時過門檻就整項0分）平均百分位28.8%，明顯拖累整體表現。這裡拆解動能因子
內部的三個子項，各自單獨排序測試，找出問題出在哪一段：

1. 純20天報酬（不設任何門檻，直接看報酬率高低排序）
2. 純60MA門檻（二元：有沒有站上季線，同分用20天報酬當次要排序）
3. 純量能比（5日均量ratio，不管有沒有過基礎門檻）

用同一批6期資料，不用重打API（股價資料共用 layer2_backtest.py 已經驗證過的
抓取邏輯）。

用法：
    python3 stock_selection/momentum_decomposition_test.py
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
    HISTORY_BUFFER_DAYS,
    N_SIMULATIONS,
    SELECTION_DATES,
    TOP_N,
    _fetch_price_history,
    _forward_end_date,
    _forward_return,
    _iso_from_ordinal,
    _momentum_inputs_as_of,
    equal_weighted_return,
    percentile_rank,
)
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402


def rank_by_pure_return(momentum_data: dict) -> list[str]:
    eligible = {c: d["return_20d_pct"] for c, d in momentum_data.items() if d["return_20d_pct"] is not None}
    return sorted(eligible, key=lambda c: eligible[c], reverse=True)


def rank_by_ma60_gate(momentum_data: dict) -> list[str]:
    eligible = {
        c: d
        for c, d in momentum_data.items()
        if d["ma60"] is not None and d["latest_close"] is not None and d["return_20d_pct"] is not None
    }
    return sorted(
        eligible,
        key=lambda c: (eligible[c]["latest_close"] <= eligible[c]["ma60"], -eligible[c]["return_20d_pct"]),
    )


def rank_by_volume_ratio(momentum_data: dict) -> list[str]:
    eligible = {c: d["volume_ratio_5d"] for c, d in momentum_data.items() if d["volume_ratio_5d"] is not None}
    return sorted(eligible, key=lambda c: eligible[c], reverse=True)


def evaluate_ranking(ranked_codes: list[str], forward_returns: dict, universe_codes: list[str], seed_key: str) -> dict | None:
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

    print(f"抓取 {len(universe_codes)} 檔股票完整歷史股價...")
    price_histories = {
        code: _fetch_price_history(code, official_universe, fetch_start, latest_forward_end)
        for code in universe_codes
    }

    factor_names = ["純20天報酬", "純60MA門檻(同分用20天報酬)", "純量能比"]
    all_percentiles = {name: [] for name in factor_names}
    all_beat_bench = {name: 0 for name in factor_names}
    valid_episodes = 0

    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"\n=== T={selection_date} ===")

        momentum_data = {}
        forward_returns = {}
        for code in universe_codes:
            history = price_histories.get(code)
            if history is None or history.empty:
                continue
            momentum_data[code] = _momentum_inputs_as_of(history, selection_date)
            fr = _forward_return(history, selection_date, forward_end_date)
            if fr is not None:
                forward_returns[code] = fr

        rankings = {
            "純20天報酬": rank_by_pure_return(momentum_data),
            "純60MA門檻(同分用20天報酬)": rank_by_ma60_gate(momentum_data),
            "純量能比": rank_by_volume_ratio(momentum_data),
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

        episode_has_result = False
        for name, ranked in rankings.items():
            result = evaluate_ranking(ranked, forward_returns, universe_codes, f"{selection_date}_{name}")
            if result is None:
                print(f"{name}：資料不足")
                continue
            episode_has_result = True
            all_percentiles[name].append(result["percentile"])
            if benchmark_return is not None and result["real_return"] > benchmark_return:
                all_beat_bench[name] += 1
            print(f"{name}：報酬{result['real_return']:.2%}，百分位{result['percentile']}%")

        if episode_has_result:
            valid_episodes += 1
        bench_str = f"{benchmark_return:.2%}" if benchmark_return is not None else "N/A"
        print(f"0050：{bench_str}")

    print("\n" + "=" * 60)
    print(f"彙整 {valid_episodes} 期：")
    print(f"{'子項':<28}{'平均百分位':<12}{'贏0050':<10}")
    for name in factor_names:
        percentiles = all_percentiles[name]
        avg = sum(percentiles) / len(percentiles) if percentiles else 0.0
        print(f"{name:<28}{avg:.1f}%        {all_beat_bench[name]}/{len(percentiles)}")


if __name__ == "__main__":
    main()
