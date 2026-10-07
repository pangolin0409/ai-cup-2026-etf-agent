"""
選股品質蒙地卡羅健康檢查（2026-09-27）

回答的問題：Layer1-3選出來的股票，是不是真的比隨機選的好？

方法：拿目前真實的Layer3選股結果（stock_selection/output/layer3_final_selection.json），
用「等權重」算一段期間的實際報酬率，跟「從150檔母體隨機抽同樣檔數、重複1000次」的報酬率
分布比較，看真實選股落在第幾百分位；同時算0050大盤同期報酬當第二個參照點。

【已知限制，不是嚴謹的多期回測，只是健康檢查】
1. 樣本數=1（只有一次選股事件），不管結果贏不贏隨機分布，統計上都不能下「策略有效/
   無效」的結論，只能當一個資料點。
2. 目前這次選股是2026-09-25產生的，到最近一個真實交易日(2026-09-24)之間完全沒有
   前瞻交易日（9/25休市、9/26-27週末）。這裡改用回溯窗口驗證：把「選股日」往前挪到
   2026-09-08，測到最近一個真實交易日2026-09-24（約12個交易日），拿當時到現在「已經
   選出來的這28檔」去算這段期間報酬——但這28檔實際上是用2026-09-25當時的基本面資料
   選出來的，不是用9/8當時的資料選的，所以嚴格來說有一點點「未來函數」（用了選股當下
   還不存在的後見之明），不是完全乾淨的回測，只能當初步健康檢查、驗證整套回測工具鏈
   邏輯是否正確。真正乾淨的多期回測，需要在每個歷史日期各自重跑一次Layer1-3（見對話
   紀錄「方案二」）。

用法：
    python3 stock_selection/monte_carlo_backtest.py
"""

import csv
import json
import random
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import yfinance as yf  # noqa: E402

from config import settings  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402

START_DATE = "2026-09-08"
END_DATE = "2026-09-24"  # 最近一個真實交易日，見模組說明
N_SIMULATIONS = 1000
BENCHMARK_TICKER = "0050.TW"

FINAL_SELECTION_PATH = Path(__file__).resolve().parent / "output" / "layer3_final_selection.json"


def _ticker_symbol(code: str, official_universe: dict) -> str:
    market_type = official_universe.get(code, {}).get("market_type", "上市")
    suffix = ".TWO" if market_type == "上櫃" else ".TW"
    return f"{code}{suffix}"


def fetch_forward_returns(codes: list[str], official_universe: dict, start: str, end: str) -> dict[str, float]:
    """算每檔股票從start到end（含頭尾）的報酬率，查不到資料的股票不會出現在結果裡。"""

    returns: dict[str, float] = {}
    for code in codes:
        ticker_symbol = _ticker_symbol(code, official_universe)
        try:
            history = yf.Ticker(ticker_symbol).history(start=start, end=end, auto_adjust=False)
            history = history.dropna(subset=["Close"])
            if history.empty:
                continue
            # 取窗口內第一筆跟最後一筆收盤價（不一定剛好是start/end當天，可能停牌）
            start_close = float(history["Close"].iloc[0])
            end_close = float(history["Close"].iloc[-1])
            if start_close <= 0:
                continue
            returns[code] = (end_close / start_close) - 1.0
        except Exception:  # noqa: BLE001 - 單檔查詢失敗不該讓整個回測掛掉
            continue
    return returns


def equal_weighted_return(codes: list[str], returns: dict[str, float]) -> float | None:
    """指定股票清單的等權重報酬率，查不到報酬率的股票不計入（也不計入分母）。"""

    available = [returns[c] for c in codes if c in returns]
    if not available:
        return None
    return sum(available) / len(available)


def run_monte_carlo(universe_codes: list[str], returns: dict[str, float], sample_size: int, n_simulations: int) -> list[float]:
    """從有報酬率資料的母體裡隨機抽樣（不放回），重複n_simulations次，回傳每次的等權重報酬率。"""

    pool = [c for c in universe_codes if c in returns]
    results = []
    for _ in range(n_simulations):
        sample = random.sample(pool, min(sample_size, len(pool)))
        results.append(equal_weighted_return(sample, returns))
    return results


def percentile_rank(value: float, distribution: list[float]) -> float:
    """value在distribution裡贏過幾%的樣本（0-100）。"""

    below = sum(1 for x in distribution if x < value)
    return round(100 * below / len(distribution), 1)


def main() -> None:
    final_selection = json.loads(FINAL_SELECTION_PATH.read_text(encoding="utf-8"))
    selected_codes = final_selection["selected_codes"]

    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
    official_universe = load_official_stock_universe()

    print(f"選股期間：{START_DATE} ~ {END_DATE}（見模組說明的限制）")
    print(f"母體：{len(universe_codes)} 檔，實際選股：{len(selected_codes)} 檔")
    print("抓取股價中...")

    all_codes = list(set(universe_codes) | set(selected_codes))
    returns = fetch_forward_returns(all_codes, official_universe, START_DATE, END_DATE)
    print(f"成功取得報酬率的股票數：{len(returns)}/{len(all_codes)}")

    real_return = equal_weighted_return(selected_codes, returns)
    print(f"\n真實選股（等權重）報酬率：{real_return:.4%}" if real_return is not None else "真實選股報酬率算不出來")

    print(f"跑蒙地卡羅模擬（{N_SIMULATIONS}次，每次隨機抽{len(selected_codes)}檔）...")
    random.seed(42)  # 固定種子，結果可重現
    simulated_returns = run_monte_carlo(universe_codes, returns, len(selected_codes), N_SIMULATIONS)
    simulated_returns = [r for r in simulated_returns if r is not None]

    mean_sim = sum(simulated_returns) / len(simulated_returns)
    sorted_sim = sorted(simulated_returns)
    median_sim = sorted_sim[len(sorted_sim) // 2]
    min_sim, max_sim = sorted_sim[0], sorted_sim[-1]

    print(f"\n隨機分布：平均 {mean_sim:.4%}，中位數 {median_sim:.4%}，範圍 [{min_sim:.4%}, {max_sim:.4%}]")

    if real_return is not None:
        rank = percentile_rank(real_return, simulated_returns)
        print(f"真實選股贏過隨機分布中的 {rank}% 樣本")

    # 0050 不在official_universe裡（不是150檔候選池成員），直接查詢完整ticker
    try:
        history = yf.Ticker(BENCHMARK_TICKER).history(start=START_DATE, end=END_DATE, auto_adjust=False)
        history = history.dropna(subset=["Close"])
        benchmark_return = float(history["Close"].iloc[-1] / history["Close"].iloc[0] - 1.0)
        print(f"0050大盤同期報酬率：{benchmark_return:.4%}")
    except Exception as exc:  # noqa: BLE001
        print(f"0050查詢失敗：{exc}")

    # 簡易文字直方圖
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
        marker = " <== 真實選股" if real_return is not None and bucket_start <= real_return < bucket_start + bucket_width else ""
        print(f"  {bucket_start:+.2%} | {bar}{marker}")


if __name__ == "__main__":
    main()
