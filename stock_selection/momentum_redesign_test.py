"""
動能因子重新設計測試（2026-09-27）

momentum_decomposition_test.py 測出「純量能比」單獨排序表現很好（67.2%百分位，
5/6贏大盤），「純20天報酬/60MA門檻」單獨排序表現差（32-34%，低於隨機）。這裡
測把動能因子換成「量能比連續分級（不設價格動能門檻）」之後，**放回完整Layer2
三因子組合**（跟法人籌碼、營收加速度一起加權），綜合分數的表現有沒有真的改善
——不是只看動能因子單獨的表現，是看換掉動能公式之後，完整選股系統的表現。

新動能公式（0-40分，維持跟原公式一樣的滿分刻度，方便直接比較）：
    ratio > 2.0         → 40分
    1.6 < ratio <= 2.0  → 30分
    1.2 < ratio <= 1.6  → 20分
    ratio <= 1.2 或缺資料 → 0分
不設60MA/20天報酬門檻——這兩個子項單獨測是負向訊號，不只是「沒用」，混進公式
會稀釋量能比的區分度，所以直接拿掉，不是「解除門檻鎖定」而已。

用法：
    python3 stock_selection/momentum_redesign_test.py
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
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402

NEW_MOMENTUM_MAX_SCORE = 40


def new_momentum_score(volume_ratio_5d: float | None) -> float:
    if volume_ratio_5d is None:
        return 0.0
    if volume_ratio_5d > 2.0:
        return 40.0
    if volume_ratio_5d > 1.6:
        return 30.0
    if volume_ratio_5d > 1.2:
        return 20.0
    return 0.0


def combined_score_with_new_momentum(stock_data: dict, weights: dict) -> float:
    """跟 layer2_weight_search.weighted_score() 同一套邏輯，只是動能子項換成新公式。"""

    total = 0.0
    total_weight = 0.0
    if stock_data["new_momentum_score"] is not None:
        total += (stock_data["new_momentum_score"] / NEW_MOMENTUM_MAX_SCORE) * weights["momentum"]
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

    baseline_weights = {"momentum": 40, "institutional": 30, "revenue": 30}

    old_percentiles, new_percentiles = [], []
    old_beat_bench, new_beat_bench = 0, 0
    valid_episodes = 0

    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        print(f"\n=== T={selection_date} ===")

        raw = collect_episode_raw_data(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
        per_stock = raw["per_stock"]
        forward_returns = raw["forward_returns"]

        # 舊公式綜合分數（沿用collect_episode_raw_data算好的combined_score_pct，就是原本40/30/30）
        old_scores = {code: d["combined_score_pct"] for code, d in per_stock.items()}

        # 新公式：動能子項換成量能比連續分級，其他兩項不變
        new_stock_data = {}
        for code, d in per_stock.items():
            history = price_histories.get(code)
            if history is None or history.empty:
                continue
            momentum_inputs = _momentum_inputs_as_of(history, selection_date)
            new_stock_data[code] = {
                **d,
                "new_momentum_score": new_momentum_score(momentum_inputs["volume_ratio_5d"]),
            }
        new_scores = {code: combined_score_with_new_momentum(d, baseline_weights) for code, d in new_stock_data.items()}

        old_result = rank_and_test(old_scores, forward_returns, universe_codes, f"{selection_date}_old")
        new_result = rank_and_test(new_scores, forward_returns, universe_codes, f"{selection_date}_new")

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

        if old_result is None or new_result is None:
            print("資料不足，跳過")
            continue

        valid_episodes += 1
        old_percentiles.append(old_result["percentile"])
        new_percentiles.append(new_result["percentile"])
        if benchmark_return is not None:
            if old_result["real_return"] > benchmark_return:
                old_beat_bench += 1
            if new_result["real_return"] > benchmark_return:
                new_beat_bench += 1

        bench_str = f"{benchmark_return:.2%}" if benchmark_return is not None else "N/A"
        print(
            f"舊公式(60MA+20天報酬+量能AND)：報酬{old_result['real_return']:.2%}，百分位{old_result['percentile']}%  |  "
            f"新公式(純量能連續分級)：報酬{new_result['real_return']:.2%}，百分位{new_result['percentile']}%  |  "
            f"0050：{bench_str}"
        )

    print("\n" + "=" * 60)
    print(f"彙整 {valid_episodes} 期：")
    if old_percentiles:
        print(f"舊公式：平均百分位 {sum(old_percentiles)/len(old_percentiles):.1f}%，贏0050 {old_beat_bench}/{valid_episodes}")
        print(f"新公式：平均百分位 {sum(new_percentiles)/len(new_percentiles):.1f}%，贏0050 {new_beat_bench}/{valid_episodes}")


if __name__ == "__main__":
    main()
