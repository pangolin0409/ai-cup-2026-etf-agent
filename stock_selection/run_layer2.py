"""
CLI 入口：對第一層合格股跑第二層多因子打分，輸出兩份結果：
- output/layer2_result.csv：完整排序結果，全部輸出，不切檔數
- output/layer2_candidates.csv：只留排名前 CANDIDATES_TOP_N 檔，給第三層當候選池

用法：
    python3 stock_selection/run_layer2.py

前提：先跑過 stock_selection/run_layer1.py，這裡會讀
output/layer1_result.csv 裡 passed=True 的股票當輸入範圍。
"""

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import data_sources as ds  # noqa: E402
from layer2_filter import (  # noqa: E402
    calculate_ma60,
    calculate_return_20d_pct,
    calculate_volume_ratio_5d,
    compute_layer2_score,
    sort_key,
)

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
LAYER1_RESULT_PATH = OUTPUT_DIR / "layer1_result.csv"
RESULT_CSV_PATH = OUTPUT_DIR / "layer2_result.csv"
CANDIDATES_CSV_PATH = OUTPUT_DIR / "layer2_candidates.csv"

# 交給第三層的候選池大小。用排名前N檔，不是分數門檻——分數門檻會隨當天市況
# 忽大忽小（大盤普遍走弱時很多股票連動能基礎門檻都過不了，門檻切出來的檔數
# 會系統性變少），排名前N檔數量固定，第三層拿到的候選池大小才穩定。
CANDIDATES_TOP_N = 40

CSV_FIELDNAMES = [
    "rank",
    "code",
    "name",
    "market_type",
    "sector_main",
    "score_pct",
    "total_score",
    "max_possible_score",
    "momentum_score",
    "momentum_base_passed",
    "momentum_volume_bonus",
    "momentum_above_ma60",
    "momentum_return_20d_pct",
    "momentum_volume_ratio_5d",
    "momentum_reason",
    "institutional_score",
    "institutional_trust_buy_days_5d",
    "institutional_foreign_trust_ratio",
    "institutional_reason",
    "revenue_acceleration_score",
    "revenue_acceleration_pct",
    "revenue_acceleration_reason",
]


def _load_layer1_passed_stocks() -> list[dict]:
    if not LAYER1_RESULT_PATH.exists():
        raise SystemExit(f"找不到 {LAYER1_RESULT_PATH}，請先跑 python3 stock_selection/run_layer1.py")

    universe_by_code = {s["code"]: s for s in ds.load_stock_universe()}
    passed_stocks = []
    with open(LAYER1_RESULT_PATH, encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            if row["passed"] == "True" and row["code"] in universe_by_code:
                passed_stocks.append(universe_by_code[row["code"]])
    return passed_stocks


def _previous_period(year_roc: int, month: int) -> tuple[int, int]:
    if month == 1:
        return year_roc - 1, 12
    return year_roc, month - 1


def _flatten(result: dict) -> dict:
    momentum = result["momentum"]
    institutional = result["institutional"]
    revenue = result["revenue_acceleration"]
    return {
        "code": result["code"],
        "name": result["name"],
        "market_type": result["market_type"],
        "sector_main": result["sector_main"],
        "score_pct": result["score_pct"],
        "total_score": result["total_score"],
        "max_possible_score": result["max_possible_score"],
        "momentum_score": momentum["score"],
        "momentum_base_passed": momentum.get("base_passed"),
        "momentum_volume_bonus": momentum.get("volume_bonus"),
        "momentum_above_ma60": momentum.get("above_ma60"),
        "momentum_return_20d_pct": momentum.get("return_20d_pct"),
        "momentum_volume_ratio_5d": momentum.get("volume_ratio_5d"),
        "momentum_reason": momentum.get("reason", ""),
        "institutional_score": institutional["score"],
        "institutional_trust_buy_days_5d": institutional.get("trust_buy_days_5d"),
        "institutional_foreign_trust_ratio": institutional.get("foreign_trust_net_buy_ratio"),
        "institutional_reason": institutional.get("reason", ""),
        "revenue_acceleration_score": revenue["score"],
        "revenue_acceleration_pct": revenue.get("acceleration_pct"),
        "revenue_acceleration_reason": revenue.get("reason", ""),
    }


def run() -> list[dict]:
    stocks = _load_layer1_passed_stocks()
    print(f"第一層合格股共 {len(stocks)} 檔，開始跑第二層打分...")

    current_month_revenue = ds.fetch_all_monthly_revenue()
    sample_period = next(iter(current_month_revenue.values()))["data_month"]  # 例如 "11508"
    current_year_roc, current_month = int(sample_period[:3]), int(sample_period[3:])
    prev_year_roc, prev_month = _previous_period(current_year_roc, current_month)
    print(f"當月營收期別：民國{current_year_roc}年{current_month}月，上月：民國{prev_year_roc}年{prev_month}月")

    prev_month_revenue_twse = ds.fetch_monthly_revenue_for_period(prev_year_roc, prev_month, ds.MARKET_TYPE_TWSE)
    prev_month_revenue_tpex = ds.fetch_monthly_revenue_for_period(prev_year_roc, prev_month, ds.MARKET_TYPE_TPEX)
    prev_month_revenue = {**prev_month_revenue_twse, **prev_month_revenue_tpex}

    ds.fetch_all_institutional_flow_twse()  # 先一次打完全市場，後面逐檔查表就不用再打API

    results = []
    for i, stock in enumerate(stocks, start=1):
        code = stock["code"]
        print(f"[{i}/{len(stocks)}] {code} {stock['name']} ...", end=" ", flush=True)
        try:
            price_history = ds.fetch_price_history_extended(code, stock["market_type"])
        except Exception as exc:  # noqa: BLE001 - 單檔抓失敗不該讓整批中斷
            print(f"跳過（{exc}）")
            continue

        latest_close = price_history[-1]["close"] if price_history else None
        ma60 = calculate_ma60(price_history)
        return_20d_pct = calculate_return_20d_pct(price_history)
        volume_ratio_5d = calculate_volume_ratio_5d(price_history)
        daily_volumes_5d = [day["shares_traded"] for day in price_history[-5:]]

        flow = ds.fetch_institutional_flow(code, stock["market_type"], daily_volumes_5d)

        current_yoy = current_month_revenue.get(code, {}).get("yoy_pct")
        last_yoy = prev_month_revenue.get(code, {}).get("yoy_pct")

        result = compute_layer2_score(
            stock,
            latest_close=latest_close,
            ma60=ma60,
            return_20d_pct=return_20d_pct,
            volume_ratio_5d=volume_ratio_5d,
            trust_buy_days_5d=flow["trust_buy_days_5d"],
            foreign_trust_net_buy_ratio=flow["foreign_trust_net_buy_ratio"],
            trust_net_buy_shares_5d=flow["trust_net_buy_shares_5d"],
            current_month_yoy_pct=current_yoy,
            last_month_yoy_pct=last_yoy,
        )
        results.append(result)
        print(f"得分比例 {result['score_pct']}%（{result['total_score']}/{result['max_possible_score']}分）")

    results.sort(key=sort_key)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _write_ranked_csv(RESULT_CSV_PATH, results)
    _write_ranked_csv(CANDIDATES_CSV_PATH, results[:CANDIDATES_TOP_N])

    print(f"\n完成：{len(results)} 檔完整排序結果存在 {RESULT_CSV_PATH}")
    print(f"候選池（前 {CANDIDATES_TOP_N} 檔）存在 {CANDIDATES_CSV_PATH}")
    return results


def _write_ranked_csv(path: Path, ranked_results: list[dict]) -> None:
    """把已經排好序的結果寫成CSV，rank欄位依清單順序編號。候選池是完整排序
    結果的前綴（top N），所以候選池裡的rank跟完整排序結果裡的rank是同一組
    數字，不會對不起來。
    """

    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for rank, result in enumerate(ranked_results, start=1):
            row = _flatten(result)
            row["rank"] = rank
            writer.writerow(row)


if __name__ == "__main__":
    run()
