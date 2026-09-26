"""
CLI 入口：對官方150檔名單跑一次第一層篩選，輸出逐檔明細到
stock_selection/output/layer1_result.csv。

用法：
    python3 stock_selection/run_layer1.py

150檔 x 好幾種資料源，網路來回次數不少，跑一次可能要幾分鐘；有本地快取
（stock_selection/output/raw_cache/），中斷重跑不會從頭再抓一次已經抓過的。
想強制重新抓最新資料，把 output/raw_cache/ 整個資料夾刪掉再跑。
"""

import csv
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import data_sources as ds  # noqa: E402
from layer1_filter import evaluate_layer1  # noqa: E402

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
RESULT_CSV_PATH = OUTPUT_DIR / "layer1_result.csv"

CSV_FIELDNAMES = [
    "code",
    "name",
    "market_type",
    "sector_main",
    "passed",
    "volume_value",
    "volume_threshold",
    "volume_passed",
    "volume_reason",
    "eps_trailing_4q_value",
    "eps_trailing_4q_passed",
    "eps_trailing_4q_reason",
    "revenue_yoy_value",
    "revenue_yoy_passed",
    "revenue_yoy_reason",
    "margin_to_market_cap_value",
    "margin_to_market_cap_passed",
    "margin_to_market_cap_reason",
    "no_consecutive_losses_value",
    "no_consecutive_losses_passed",
    "no_consecutive_losses_reason",
    "no_limit_down_value",
    "no_limit_down_passed",
    "no_limit_down_reason",
]


def _flatten(result: dict) -> dict:
    """把逐條件明細攤平成一列 CSV。每項條件除了數值/通過與否，還帶一個
    reason 欄位——查無資料（reason="查無...資料"）跟「真的算出不合格的數字」
    在 CSV 上原本都只是空白格，分不出來，加這欄才看得出差在哪。豁免產業
    （見 layer1_filter.py 的 REVENUE_YOY_EXEMPT_SECTORS）也會顯示豁免原因，
    不是只有失敗才有 reason。
    """

    row = {
        "code": result["code"],
        "name": result["name"],
        "market_type": result["market_type"],
        "sector_main": result["sector_main"],
        "passed": result["passed"],
    }
    for check_name, check in result["checks"].items():
        row[f"{check_name}_value"] = check["value"]
        row[f"{check_name}_passed"] = check["passed"]
        row[f"{check_name}_reason"] = check.get("reason", "")
    return row


def run() -> list[dict]:
    universe = ds.load_stock_universe()
    print(f"官方名單共 {len(universe)} 檔，開始抓資料...")

    monthly_revenue = ds.fetch_all_monthly_revenue()
    margin_balance = ds.fetch_all_margin_balance()
    print(f"月營收資料 {len(monthly_revenue)} 檔、融資餘額資料 {len(margin_balance)} 檔，開始逐檔查歷史行情與財報...")

    results = []
    for i, stock in enumerate(universe, start=1):
        code = stock["code"]
        print(f"[{i}/{len(universe)}] {code} {stock['name']} ...", end=" ", flush=True)
        try:
            daily_history = ds.fetch_daily_history(code, stock["market_type"])
            fundamentals = ds.fetch_fundamentals_yfinance(code, stock["market_type"])
        except Exception as exc:  # noqa: BLE001 - 單檔抓失敗不該讓整批中斷
            print(f"跳過（{exc}）")
            continue

        result = evaluate_layer1(stock, monthly_revenue.get(code), margin_balance.get(code), daily_history, fundamentals)
        results.append(result)
        print("通過" if result["passed"] else "未通過")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    with open(RESULT_CSV_PATH, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDNAMES)
        writer.writeheader()
        for result in results:
            writer.writerow(_flatten(result))

    passed_count = sum(1 for r in results if r["passed"])
    print(f"\n完成：{len(universe)} -> {passed_count} 檔通過第一層。結果存在 {RESULT_CSV_PATH}")
    return results


if __name__ == "__main__":
    run()
