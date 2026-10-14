"""
Layer1→Layer2→Layer3 全流程「假裝是某一天」重建（2026-09-29，軌道二用）

背景：軌道二要驗證Layer3（AI總經旗標/法說會判斷）的邊際價值，需要一個乾淨、
沒有look-ahead的基準——不能直接拿「今天」重跑出來的Layer3結果往回套用到更早
的日期，那樣兩組（A有Layer3/B沒有）都會帶著同樣程度的事後諸葛優勢，雖然相對
比較還有點意義，但不夠乾淨。

2026-09-21是這次選定的重建基準日，不是隨便選的：這天剛好是Layer3賴以判斷的
總經展望報告（stock_selection/法說文本/20260921_玉山銀行_2026Q4市場投資展望.txt）
真正發布的日期，用在9/21當基準點不是時代錯置；法說會逐股摘要全部檔案最晚是
8/28，同樣都在9/21之前，沒有look-ahead風險。這是目前唯一一個「Layer3的兩份
關鍵輸入本來就合法」的重建時間點。

跟軌道一的backtest腳本（layer1_backtest.py、layer2_backtest.py）不同：那些是
「用as-of資料重算分數，直接跟forward_return比較」的純分析腳本，不會真的呼叫
Layer3的LLM。這裡是真的把Layer1→Layer2→Layer3（含Stage1逐股、Stage2跨股，
兩者都是真實LLM呼叫）串起來跑一次，產生一份可以實際拿去餵給SelectorAgent的
候選名單——這一步只需要跑一次（Layer3本來就是週更頻率，不是每天重算），
之後雙軌模擬每天只需要重跑Strategist的技術指標判斷（見已退役的 run_dual_track.py，A 組資料現在在 data/test）。

輸出（都在 stock_selection/output/dual_track/）：
- layer2_ranked_{date}.csv：Layer1通過股 x Layer2完整排序，B軌道直接拿這份
  前N檔當基準（跳過Layer3），也是A軌道候選池 + Stage1/Stage2的輸入來源
- layer3_stage1_{date}.json / layer3_stage2_{date}.json：跟正式run_layer3.py
  同樣的Stage1/Stage2原始輸出，供人工查核
- layer3_final_selection_{date}.json：A軌道基準，裁切後的最終候選名單

用法：
    python3 stock_selection/build_layer3_as_of.py --date 2026-09-21
"""

import argparse
import csv
import json
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from data_sources import (  # noqa: E402
    fetch_institutional_flow,
    fetch_monthly_revenue_for_period,
    fetch_twse_margin_balance_as_of,
)
from layer1_backtest import evaluate_layer1_as_of  # noqa: E402
from layer2_backtest import (  # noqa: E402
    HISTORY_BUFFER_DAYS,
    _available_revenue_month,
    _fetch_price_history,
    _momentum_inputs_as_of,
    _previous_month,
)
from layer2_filter import compute_layer2_score, sort_key  # noqa: E402
from layer3_cutoff import compute_target_count, select_final_holdings  # noqa: E402
from layer3_stage1 import run_stage1_for_stock  # noqa: E402
from layer3_stage2 import run_stage2  # noqa: E402
from run_layer2 import _flatten  # noqa: E402
from utils.gemini_client import GeminiClient  # noqa: E402
from utils.official_universe import load_official_stock_universe  # noqa: E402

OUTPUT_DIR = Path(__file__).resolve().parent / "output" / "dual_track"

CANDIDATE_POOL_SIZE = 40  # 跟正式 run_layer3.py 同一個候選池大小


def _iso_from_ordinal(ordinal: int) -> str:
    return date_cls.fromordinal(ordinal).isoformat()


def build_layer1_and_layer2_rows_as_of(
    as_of_date: str,
    universe_codes: list[str],
    official_universe: dict,
    sector_by_code: dict[str, str],
    name_by_code: dict[str, str],
    price_histories: dict,
) -> list[dict]:
    """對全部148檔母體，重建「as_of_date當天」Layer1通過與否+Layer2完整分數，
    回傳已經照 sort_key 排序、含 rank 欄位的 row list（形狀對齊 run_layer2.py
    的 layer2_result.csv，可以直接餵給 layer3_stage1.run_stage1_for_stock()／
    layer3_stage2.run_stage2()，不用另外轉換格式）。
    """

    as_of = date_cls.fromisoformat(as_of_date)
    current_year_roc, current_month = _available_revenue_month(as_of)
    last_year_roc, last_month = _previous_month(current_year_roc, current_month)

    revenue_twse_current = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上市")
    revenue_twse_last = fetch_monthly_revenue_for_period(last_year_roc, last_month, "上市")
    revenue_otc_current = fetch_monthly_revenue_for_period(current_year_roc, current_month, "上櫃")
    revenue_otc_last = fetch_monthly_revenue_for_period(last_year_roc, last_month, "上櫃")
    margin_by_code = fetch_twse_margin_balance_as_of(as_of_date)

    raw_results: list[dict] = []
    layer1_pass_count = 0
    for code in universe_codes:
        history = price_histories.get(code)
        if history is None or history.empty:
            continue

        market_type = official_universe.get(code, {}).get("market_type", "上市")
        revenue_current = (revenue_twse_current if market_type == "上市" else revenue_otc_current).get(code)
        revenue_last = (revenue_twse_last if market_type == "上市" else revenue_otc_last).get(code)

        layer1_result = evaluate_layer1_as_of(
            code, market_type, sector_by_code.get(code, ""), history, as_of_date, revenue_current, margin_by_code
        )
        if not layer1_result["passed"]:
            continue
        layer1_pass_count += 1

        momentum_inputs = _momentum_inputs_as_of(history, as_of_date)
        institutional = fetch_institutional_flow(
            code, market_type, momentum_inputs.get("daily_volumes_5d"), as_of_date=as_of_date
        )

        stock_info = {
            "code": code,
            "name": name_by_code.get(code, code),
            "market_type": market_type,
            "sector_main": sector_by_code.get(code, ""),
        }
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
        raw_results.append(result)

    print(f"Layer1通過檔數：{layer1_pass_count}/{len(universe_codes)}")

    # sort_key() 要讀 tiebreak_* 這幾個欄位，只存在compute_layer2_score()的原始
    # 輸出裡——_flatten()（CSV row的形狀）沒有這幾個欄位，一定要先排序、再攤平，
    # 順序反過來會KeyError（見run_layer2.py的run()同樣是先排序raw results再
    # 逐筆_flatten()寫CSV）。
    raw_results.sort(key=sort_key)
    rows = [_flatten(result) for result in raw_results]
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
    return rows


def _write_layer2_ranked_csv(path: Path, rows: list[dict]) -> None:
    fieldnames = [
        "rank", "code", "name", "market_type", "sector_main", "score_pct", "total_score", "max_possible_score",
        "momentum_score", "momentum_return_20d_pct", "momentum_volume_ratio_5d", "momentum_reason",
        "institutional_score", "institutional_trust_buy_days_5d", "institutional_foreign_trust_ratio",
        "institutional_reason", "revenue_acceleration_score", "revenue_acceleration_pct", "revenue_acceleration_reason",
    ]
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for row in rows:
            writer.writerow(row)


def build_layer3_selection_as_of(as_of_date: str) -> dict:
    """跑一次完整的Layer1→2→3，回傳兩軌各自的基準候選名單。

    Returns:
        {
            "layer3_final_selection": {"selected_codes": [...], "summary": "..."},  # A軌道
            "layer2_only_selected_codes": [...],  # B軌道（同一批Layer2排序，跳過Layer3）
        }
    """

    with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        universe_rows = list(csv.DictReader(f))
    universe_codes = [row["stock_code"] for row in universe_rows]
    sector_by_code = {row["stock_code"]: row.get("sector_main", "") for row in universe_rows}
    name_by_code = {row["stock_code"]: row.get("stock_name", row["stock_code"]) for row in universe_rows}
    official_universe = load_official_stock_universe()

    fetch_start = _iso_from_ordinal(date_cls.fromisoformat(as_of_date).toordinal() - HISTORY_BUFFER_DAYS)
    print(f"抓取 {len(universe_codes)} 檔股票歷史股價（{fetch_start} ~ {as_of_date}）...")
    price_histories = {
        code: _fetch_price_history(code, official_universe, fetch_start, as_of_date)
        for code in universe_codes
    }

    print(f"\n=== 重建 {as_of_date} 當天的 Layer1 + Layer2 ===")
    rows = build_layer1_and_layer2_rows_as_of(
        as_of_date, universe_codes, official_universe, sector_by_code, name_by_code, price_histories
    )
    print(f"Layer2完整排序：{len(rows)} 檔")

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    layer2_csv_path = OUTPUT_DIR / f"layer2_ranked_{as_of_date}.csv"
    _write_layer2_ranked_csv(layer2_csv_path, rows)
    print(f"已寫入 {layer2_csv_path}")

    layer2_only_selected_codes = [row["code"] for row in rows[: settings.SELECTOR_TARGET_MAX]]

    candidates = rows[:CANDIDATE_POOL_SIZE]
    layer2_rows_by_code = {row["code"]: row for row in rows}
    gemini_client = GeminiClient()

    print(f"\n=== Layer3 Stage1：逐檔判斷總經旗標與法說會重點（共 {len(candidates)} 檔）===")
    stage1_results = []
    stage1_source_counts: dict[str, int] = {}
    for row in candidates:
        result = run_stage1_for_stock(row, gemini_client, as_of_date)  # 只讀 as_of_date 以前發布的法說會
        stage1_results.append(result)
        stage1_source_counts[result["source"]] = stage1_source_counts.get(result["source"], 0) + 1
        print(f"  {row['code']} {row['name']}：{result['source']}")

    stage1_path = OUTPUT_DIR / f"layer3_stage1_{as_of_date}.json"
    stage1_path.write_text(json.dumps(stage1_results, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Stage1 完成，來源統計：{stage1_source_counts}，已寫入 {stage1_path}")

    print("\n=== Layer3 Stage2：跨股票排序 ===")
    stage2_result = run_stage2(stage1_results, layer2_rows_by_code, gemini_client)
    stage2_path = OUTPUT_DIR / f"layer3_stage2_{as_of_date}.json"
    stage2_path.write_text(json.dumps(stage2_result, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"Stage2 完成，來源：{stage2_result['source']}，已寫入 {stage2_path}")

    ranked_codes = [
        entry["code"]
        for entry in sorted(stage2_result["final_ranking"], key=lambda entry: entry["adjusted_priority"])
    ]
    stage1_by_code = {result["code"]: result for result in stage1_results}
    ranked_stage1_results = [stage1_by_code[code] for code in ranked_codes]
    target_count = compute_target_count(ranked_stage1_results)
    print(f"動態目標檔數：{target_count}")

    final_result = select_final_holdings(ranked_codes, target_count=target_count)
    final_selection = {
        "selected_codes": final_result["selected_codes"],
        "summary": final_result["summary"],
        "as_of_date": as_of_date,
    }
    final_selection_path = OUTPUT_DIR / f"layer3_final_selection_{as_of_date}.json"
    final_selection_path.write_text(json.dumps(final_selection, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"{final_result['summary']}，已寫入 {final_selection_path}")

    print(f"\nB軌道（Layer2-only）候選：{len(layer2_only_selected_codes)} 檔")

    return {
        "layer3_final_selection": final_selection,
        "layer2_only_selected_codes": layer2_only_selected_codes,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="重建某一天的Layer1→2→3選股（軌道二乾淨雙軌基準用）")
    parser.add_argument("--date", required=True, help="重建基準日，格式 YYYY-MM-DD")
    args = parser.parse_args()
    build_layer3_selection_as_of(args.date)


if __name__ == "__main__":
    main()
