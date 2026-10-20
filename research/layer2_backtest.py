"""
Layer2完整三因子（動能+法人籌碼+營收加速度）多期歷史回測（2026-09-27）

沿用 momentum_backtest.py 的「不重疊窗口」原則，但這次補上法人籌碼、營收加速度
兩個因子（動能因子已經在 momentum_backtest.py 單獨測過），並且測**多個**歷史
選股日期（每個都是固定10個交易日的前瞻窗口），不是只測一次——單一樣本雜訊太大，
這裡要把樣本數養大到有初步統計意義。

【三因子怎麼在歷史日期T重建，各自的限制】
- 動能（40%）：純股價/成交量算的，可以完全重建，沒有限制。
- 法人籌碼（30%）：TWSE的T86端點支援指定歷史日期查詢，上市股可以重建；上櫃股
  的TPEx端點只給「今天」沒有歷史查詢，上櫃股這個因子在任何歷史日期都只能算0分
  （不是bug，是資料源限制，見 stock_selection/data_sources.py 的說明）。
- 營收加速度（30%）：MOPS歷史月報封存支援任意年月查詢，但要處理「公告時間差」
  ——月營收通常次月10號左右才公告，T當下能看到的「最新月營收」不是T自己那個月，
  用 _available_revenue_month() 算對應月份，避免用到T當下還沒公告的數字（那樣
  又是一種資料洩漏）。

【還是只測Layer2，沒有Layer1、Layer3】
Layer1基本面硬濾網（EPS、連續虧損等）這次沒有套用，直接對148檔原始母體打分；
Layer3的AI總經判斷完全沒辦法回溯（見對話紀錄——總經背景文件本身有時空錯置問題），
只能等真實前瞻資料累積（main.py 每天真實執行）才能驗證。

用法：
    python3 research/layer2_backtest.py
"""

import csv
import random
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yfinance as yf  # noqa: E402

from config import settings  # noqa: E402
from stock_selection.data_sources import (  # noqa: E402
    fetch_institutional_flow,
    fetch_monthly_revenue_for_period,
)
from stock_selection.layer2_filter import (  # noqa: E402
    calculate_ma60,
    calculate_return_20d_pct,
    calculate_volume_ratio_5d,
    compute_layer2_score,
)
from utils.data.official_universe import load_official_stock_universe  # noqa: E402
from utils.runtime.trading_calendar import list_trading_days  # noqa: E402

# 選股日往回抓，每次固定10個交易日前瞻窗口，全部落在9/24（最近真實交易日）以前，
# 兩兩間隔約10個交易日（剛好等於前瞻窗口長度，相鄰兩期的報酬窗口不重疊），
# 呼應Layer3實務上每週更新的節奏。2026-09-27從6期擴到15期，往回推到2025年底，
# 想看樣本數養大之後方向還在不在（見對話紀錄：n=6時的統計力道不夠強）。
SELECTION_DATES = [
    "2026-02-26",
    "2026-03-12",
    "2026-03-26",
    "2026-04-09",
    "2026-04-23",
    "2026-05-07",
    "2026-05-21",
    "2026-06-04",
    "2026-06-18",
    "2026-07-02",
    "2026-07-16",
    "2026-07-30",
    "2026-08-13",
    "2026-08-27",
    "2026-09-10",
]
FORWARD_TRADING_DAYS = 10
TOP_N = 28
N_SIMULATIONS = 1000
BENCHMARK_TICKER = "0050.TW"
HISTORY_BUFFER_DAYS = 150  # 60MA要60個交易日+緩衝，往前抓的日曆天數


def _ticker_symbol(code: str, official_universe: dict) -> str:
    market_type = official_universe.get(code, {}).get("market_type", "上市")
    suffix = ".TWO" if market_type == "上櫃" else ".TW"
    return f"{code}{suffix}"


def _forward_end_date(selection_date: str, all_trading_days: list[str]) -> str | None:
    idx = all_trading_days.index(selection_date)
    target_idx = idx + FORWARD_TRADING_DAYS
    if target_idx >= len(all_trading_days):
        return None
    return all_trading_days[target_idx]


def _available_revenue_month(as_of_date: date_cls) -> tuple[int, int]:
    """T當下最新已公告的月營收是哪個月（民國年, 月），保守抓次月12號才算公告完成
    （官方截止約10號，留一點緩衝），避免用到T當下還沒公告的數字。

    【2026-09-29修正off-by-one】原本 day>=12 分支直接回傳 as_of_date 自己的
    月份，等於認定「T當月的營收在T當月就公告完了」——營收公告的是上個月的
    數字（次月10號左右公告），T當月自己的營收要等下個月才會公告，原本這裡
    多算了一個月，等於偷看了還沒公告的數字，是真正的look-ahead，不是可以
    忽略的邊界誤差。用 stock_selection/build_layer3_as_of.py 重建9/21當天
    的月營收時，這個bug導致去查「9月營收」（9/21當下根本不存在，MOPS查
    起來直接查無資料），才發現這個問題——修正後：day>=12回推1個月（上個月
    的營收已公告），day<12回推2個月（上個月的營收還沒公告，只能用上上個月）。
    """

    PUBLICATION_LAG_SAFETY_DAY = 12
    months_back = 1 if as_of_date.day >= PUBLICATION_LAG_SAFETY_DAY else 2
    year, month = as_of_date.year, as_of_date.month - months_back
    while month <= 0:
        year -= 1
        month += 12
    return year - 1911, month


def _previous_month(year_roc: int, month: int) -> tuple[int, int]:
    if month == 1:
        return year_roc - 1, 12
    return year_roc, month - 1


def _fetch_price_history(code: str, official_universe: dict, start: str, end: str):
    ticker_symbol = _ticker_symbol(code, official_universe)
    try:
        history = yf.Ticker(ticker_symbol).history(start=start, end=end, auto_adjust=False)
        return history.dropna(subset=["Close", "Volume"])
    except Exception:  # noqa: BLE001
        return None


def _momentum_inputs_as_of(price_history, as_of_date: str) -> dict:
    target_date = date_cls.fromisoformat(as_of_date)
    index_dates = price_history.index.date
    as_of_history = price_history[index_dates <= target_date]
    if as_of_history.empty:
        return {"latest_close": None, "ma60": None, "return_20d_pct": None, "volume_ratio_5d": None}

    daily_history = [
        {"close": float(row.Close), "shares_traded": float(row.Volume)} for row in as_of_history.itertuples()
    ]
    return {
        "latest_close": daily_history[-1]["close"],
        "ma60": calculate_ma60(daily_history),
        "return_20d_pct": calculate_return_20d_pct(daily_history),
        "volume_ratio_5d": calculate_volume_ratio_5d(daily_history),
        "daily_volumes_5d": [d["shares_traded"] for d in daily_history[-5:]],
    }


def _forward_return(price_history, forward_start: str, forward_end: str) -> float | None:
    start = date_cls.fromisoformat(forward_start)
    end = date_cls.fromisoformat(forward_end)
    index_dates = price_history.index.date
    window = price_history[(index_dates >= start) & (index_dates <= end)]
    if len(window) < 2:
        return None
    start_close = float(window["Close"].iloc[0])
    end_close = float(window["Close"].iloc[-1])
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


def collect_episode_raw_data(
    selection_date: str,
    forward_end_date: str,
    universe_codes: list[str],
    official_universe: dict,
    price_histories: dict,
) -> dict:
    """算出這一期每檔股票的三因子原始資料（score + 是否有資料）跟前瞻報酬率。

    抽成獨立函數，讓 layer2_weight_search.py 可以重用同一批抓好的資料去測
    不同權重組合，不用每個權重組合都重打一次法人籌碼/營收API。
    """

    as_of = date_cls.fromisoformat(selection_date)
    current_year_roc, current_month = _available_revenue_month(as_of)
    last_year_roc, last_month = _previous_month(current_year_roc, current_month)

    revenue_twse_current = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上市")
    revenue_twse_last = fetch_monthly_revenue_for_period(last_year_roc, last_month, "上市")
    revenue_otc_current = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上櫃")
    revenue_otc_last = fetch_monthly_revenue_for_period(last_year_roc, last_month, "上櫃")

    per_stock: dict[str, dict] = {}
    forward_returns: dict[str, float] = {}

    for code in universe_codes:
        history = price_histories.get(code)
        if history is None or history.empty:
            continue

        market_type = official_universe.get(code, {}).get("market_type", "上市")
        momentum_inputs = _momentum_inputs_as_of(history, selection_date)

        institutional = fetch_institutional_flow(
            code, market_type, momentum_inputs.get("daily_volumes_5d"), as_of_date=selection_date
        )

        revenue_current = (revenue_twse_current if market_type == "上市" else revenue_otc_current).get(code)
        revenue_last = (revenue_twse_last if market_type == "上市" else revenue_otc_last).get(code)

        stock_info = {"code": code, "name": code, "market_type": market_type}
        # 2026-09-28後 compute_layer2_score() 的動能因子已改採v1公式（只看
        # volume_ratio_5d，見 layer2_filter.py），所以這裡算出來的
        # combined_score_pct 是v1公式的分數，不再是舊AND門檻公式——下游腳本
        # （momentum_redesign_test.py等）拿它當「舊公式」基準比較的邏輯，
        # 重跑會對不上，僅供既有輸出紀錄參考。
        result = compute_layer2_score(
            stock=stock_info,
            volume_ratio_5d=momentum_inputs["volume_ratio_5d"],
            trust_buy_days_5d=institutional["trust_buy_days_5d"],
            foreign_trust_net_buy_ratio=institutional["foreign_trust_net_buy_ratio"],
            trust_net_buy_shares_5d=institutional["trust_net_buy_shares_5d"],
            current_month_yoy_pct=revenue_current["yoy_pct"] if revenue_current else None,
            last_month_yoy_pct=revenue_last["yoy_pct"] if revenue_last else None,
            return_20d_pct=momentum_inputs["return_20d_pct"],
        )
        per_stock[code] = {
            "combined_score_pct": result["score_pct"],
            "momentum_score": result["momentum"]["score"],
            "momentum_available": "reason" not in result["momentum"],
            "institutional_score": result["institutional"]["score"],
            "institutional_available": "reason" not in result["institutional"],
            "revenue_score": result["revenue_acceleration"]["score"],
            "revenue_available": "reason" not in result["revenue_acceleration"],
        }

        forward_return = _forward_return(history, selection_date, forward_end_date)
        if forward_return is not None:
            forward_returns[code] = forward_return

    return {"per_stock": per_stock, "forward_returns": forward_returns}


def run_episode(
    selection_date: str,
    forward_end_date: str,
    universe_codes: list[str],
    official_universe: dict,
    price_histories: dict,
) -> dict | None:
    print(f"\n=== 選股日 T={selection_date}，前瞻至 {forward_end_date}（{FORWARD_TRADING_DAYS}個交易日） ===")

    raw = collect_episode_raw_data(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
    per_stock = raw["per_stock"]
    forward_returns = raw["forward_returns"]

    combined_scores = {code: d["combined_score_pct"] for code, d in per_stock.items()}
    momentum_scores = {code: d["momentum_score"] for code, d in per_stock.items()}
    institutional_scores = {code: d["institutional_score"] for code, d in per_stock.items()}
    revenue_scores = {code: d["revenue_score"] for code, d in per_stock.items()}

    factor_results = {}
    for factor_name, scores in [
        ("綜合(動能+籌碼+營收)", combined_scores),
        ("動能單獨", momentum_scores),
        ("法人籌碼單獨", institutional_scores),
        ("營收加速度單獨", revenue_scores),
    ]:
        factor_results[factor_name] = _rank_and_test(scores, forward_returns, universe_codes, selection_date)

    if factor_results["綜合(動能+籌碼+營收)"] is None:
        print("這期資料不足，跳過")
        return None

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

    print(f"{'因子':<20}{'報酬率':<12}{'隨機平均':<12}{'百分位':<8}")
    for factor_name, result in factor_results.items():
        if result is None:
            print(f"{factor_name:<20}資料不足")
            continue
        print(f"{factor_name:<20}{result['real_return']:.2%}      {result['random_mean']:.2%}      {result['percentile']}%")
    print(f"0050同期報酬率：{benchmark_return:.4%}" if benchmark_return is not None else "0050資料不足")

    return {
        "selection_date": selection_date,
        "forward_end_date": forward_end_date,
        "factor_results": factor_results,
        "benchmark_return": benchmark_return,
    }


def _rank_and_test(
    scores: dict[str, float], forward_returns: dict[str, float], universe_codes: list[str], selection_date: str
) -> dict | None:
    """給一組{code: 分數}，排序取前TOP_N檔，算前瞻報酬+蒙地卡羅百分位。"""

    ranked_codes = sorted(scores, key=lambda c: scores[c], reverse=True)
    top_codes = ranked_codes[:TOP_N]

    real_return = equal_weighted_return(top_codes, forward_returns)
    if real_return is None:
        return None

    random.seed(hash(selection_date) % (2**32))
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


def _iso_from_ordinal(ordinal: int) -> str:
    return date_cls.fromordinal(ordinal).isoformat()


def main() -> None:
    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
    official_universe = load_official_stock_universe()

    all_trading_days = list_trading_days("2026-01-01", "2026-09-24")

    earliest_selection = min(SELECTION_DATES)
    latest_forward_end = max(
        _forward_end_date(d, all_trading_days) or d for d in SELECTION_DATES
    )
    fetch_start = _iso_from_ordinal(date_cls.fromisoformat(earliest_selection).toordinal() - HISTORY_BUFFER_DAYS)

    print(f"抓取 {len(universe_codes)} 檔股票完整歷史股價（{fetch_start} ~ {latest_forward_end}）...")
    price_histories = {
        code: _fetch_price_history(code, official_universe, fetch_start, latest_forward_end)
        for code in universe_codes
    }
    print("股價抓取完成，開始逐期回測...")

    episodes = []
    for selection_date in SELECTION_DATES:
        forward_end_date = _forward_end_date(selection_date, all_trading_days)
        if forward_end_date is None:
            continue
        result = run_episode(selection_date, forward_end_date, universe_codes, official_universe, price_histories)
        if result:
            episodes.append(result)

    print("\n" + "=" * 60)
    print(f"彙整 {len(episodes)} 期結果，逐因子拆解：\n")

    factor_names = ["綜合(動能+籌碼+營收)", "動能單獨", "法人籌碼單獨", "營收加速度單獨"]
    for factor_name in factor_names:
        print(f"--- {factor_name} ---")
        print(f"{'選股日':<12}{'前瞻至':<12}{'報酬率':<10}{'隨機平均':<10}{'百分位':<8}{'0050報酬':<10}")
        valid_episodes = [e for e in episodes if e["factor_results"].get(factor_name) is not None]
        for e in valid_episodes:
            r = e["factor_results"][factor_name]
            bench = f"{e['benchmark_return']:.2%}" if e["benchmark_return"] is not None else "N/A"
            print(
                f"{e['selection_date']:<12}{e['forward_end_date']:<12}{r['real_return']:.2%}    "
                f"{r['random_mean']:.2%}    {r['percentile']}%    {bench}"
            )
        if valid_episodes:
            avg_percentile = sum(e["factor_results"][factor_name]["percentile"] for e in valid_episodes) / len(
                valid_episodes
            )
            win_count = sum(1 for e in valid_episodes if e["factor_results"][factor_name]["percentile"] > 50)
            beat_benchmark_count = sum(
                1
                for e in valid_episodes
                if e["benchmark_return"] is not None
                and e["factor_results"][factor_name]["real_return"] > e["benchmark_return"]
            )
            print(
                f"平均百分位：{avg_percentile:.1f}%，贏過隨機中位數：{win_count}/{len(valid_episodes)}，"
                f"贏過0050：{beat_benchmark_count}/{len(valid_episodes)}"
            )
        print()


if __name__ == "__main__":
    main()
