"""
新舊動能公式診斷（2026-09-27）

momentum_redesign_test.py 測出15期裡「新公式贏8期、輸7期，但贏的時候贏很多、
輸的時候輸得溫和」，這裡追兩個問題：

1. 贏輸的期別，是不是對應得到可辨識的市場狀態（大盤報酬、波動度）？
2. 新舊公式選出的前28檔，重疊率多高？差異的股票有沒有系統性傾向
   （例如新公式是不是偏好上櫃/爆量股，天生波動性就比較大）？

用法：
    python3 stock_selection/momentum_redesign_diagnostics.py
"""

import csv
import statistics
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from stock_selection.layer2_backtest import (  # noqa: E402
    BENCHMARK_TICKER,
    HISTORY_BUFFER_DAYS,
    SELECTION_DATES,
    TOP_N,
    _fetch_price_history,
    _forward_end_date,
    _forward_return,
    _iso_from_ordinal,
    _momentum_inputs_as_of,
    collect_episode_raw_data,
)
from stock_selection.layer2_weight_search import rank_and_test  # noqa: E402
from stock_selection.momentum_redesign_test import combined_score_with_new_momentum, new_momentum_score  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402
from utils.trading_calendar import list_trading_days  # noqa: E402

import yfinance as yf  # noqa: E402

BASELINE_WEIGHTS = {"momentum": 40, "institutional": 30, "revenue": 30}


def compute_window_volatility(price_history, selection_date: str, forward_end_date: str) -> float | None:
    """窗口內0050的日報酬標準差（年化前的原始日波動度），衡量這段期間震盪程度。"""

    start = date_cls.fromisoformat(selection_date)
    end = date_cls.fromisoformat(forward_end_date)
    index_dates = price_history.index.date
    window = price_history[(index_dates >= start) & (index_dates <= end)]
    closes = window["Close"].tolist()
    if len(closes) < 3:
        return None
    daily_returns = [(closes[i] / closes[i - 1] - 1) for i in range(1, len(closes)) if closes[i - 1] > 0]
    if len(daily_returns) < 2:
        return None
    return statistics.stdev(daily_returns)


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

    bench_history_full = yf.Ticker(BENCHMARK_TICKER).history(start=fetch_start, end=latest_forward_end, auto_adjust=False)
    bench_history_full = bench_history_full.dropna(subset=["Close"])

    print(f"\n{'選股日':<12}{'0050報酬':<10}{'0050波動度':<12}{'新-舊百分位差':<14}{'重疊檔數':<10}{'新獨有上櫃比例':<14}")

    rows = []
    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue

        raw = collect_episode_raw_data(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
        per_stock = raw["per_stock"]
        forward_returns = raw["forward_returns"]

        old_scores = {code: d["combined_score_pct"] for code, d in per_stock.items()}
        new_stock_data = {}
        for code, d in per_stock.items():
            history = price_histories.get(code)
            if history is None or history.empty:
                continue
            momentum_inputs = _momentum_inputs_as_of(history, selection_date)
            new_stock_data[code] = {**d, "new_momentum_score": new_momentum_score(momentum_inputs["volume_ratio_5d"])}
        new_scores = {code: combined_score_with_new_momentum(d, BASELINE_WEIGHTS) for code, d in new_stock_data.items()}

        old_result = rank_and_test(old_scores, forward_returns, universe_codes, f"{selection_date}_old")
        new_result = rank_and_test(new_scores, forward_returns, universe_codes, f"{selection_date}_new")
        if old_result is None or new_result is None:
            continue

        old_top28 = set(sorted(old_scores, key=lambda c: old_scores[c], reverse=True)[:TOP_N])
        new_top28 = set(sorted(new_scores, key=lambda c: new_scores[c], reverse=True)[:TOP_N])
        overlap = len(old_top28 & new_top28)
        new_only = new_top28 - old_top28

        new_only_otc = sum(
            1 for c in new_only if official_universe.get(c, {}).get("market_type") == "上櫃"
        )
        new_only_otc_ratio = (new_only_otc / len(new_only) * 100) if new_only else 0.0

        bench_return = _forward_return(bench_history_full, selection_date, forward_end_date)
        bench_volatility = compute_window_volatility(bench_history_full, selection_date, forward_end_date)

        percentile_diff = new_result["percentile"] - old_result["percentile"]

        rows.append(
            {
                "selection_date": selection_date,
                "bench_return": bench_return,
                "bench_volatility": bench_volatility,
                "percentile_diff": percentile_diff,
                "overlap": overlap,
                "new_only_otc_ratio": new_only_otc_ratio,
                "new_only_count": len(new_only),
            }
        )

        bench_str = f"{bench_return:.2%}" if bench_return is not None else "N/A"
        vol_str = f"{bench_volatility:.4f}" if bench_volatility is not None else "N/A"
        print(
            f"{selection_date:<12}{bench_str:<10}{vol_str:<12}{percentile_diff:+.1f}          "
            f"{overlap}/{TOP_N}      {new_only_otc_ratio:.0f}%"
        )

    print("\n" + "=" * 70)
    print("角度1：贏輸期跟市場狀態的關係\n")

    winners = [r for r in rows if r["percentile_diff"] > 0]
    losers = [r for r in rows if r["percentile_diff"] <= 0]

    def _avg(values):
        clean = [v for v in values if v is not None]
        return sum(clean) / len(clean) if clean else None

    print(f"新公式贏的{len(winners)}期：0050平均報酬 {_avg([r['bench_return'] for r in winners]):.2%}，"
          f"平均波動度 {_avg([r['bench_volatility'] for r in winners]):.4f}")
    print(f"新公式輸的{len(losers)}期：0050平均報酬 {_avg([r['bench_return'] for r in losers]):.2%}，"
          f"平均波動度 {_avg([r['bench_volatility'] for r in losers]):.4f}")

    print("\n角度2：新舊公式選股重疊率\n")
    avg_overlap = _avg([r["overlap"] for r in rows])
    avg_new_only_otc = _avg([r["new_only_otc_ratio"] for r in rows])
    print(f"平均重疊檔數：{avg_overlap:.1f}/{TOP_N}（{avg_overlap/TOP_N*100:.0f}%）")
    print(f"新公式獨有的股票裡，平均 {avg_new_only_otc:.0f}% 是上櫃股")


if __name__ == "__main__":
    main()
