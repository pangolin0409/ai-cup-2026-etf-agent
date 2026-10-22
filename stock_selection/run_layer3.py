"""
CLI 入口：對 Layer2 候選池跑 Layer3（總經旗標 Stage1 + 跨股排序 Stage2），
再裁切到官方硬規則的 20-30 檔，輸出三份結果：
- output/layer3_stage1_result.json：每檔候選股的旗標判斷（逐股獨立呼叫）
- output/layer3_stage2_result.json：跨股排序結果（單次呼叫）
- output/layer3_final_selection.json：裁切後的最終候選名單

用法：
    python3 stock_selection/run_layer3.py

前提：先跑過 run_layer1.py + run_layer2.py，這裡讀 output/layer2_candidates.csv
當候選池。需要 GOOGLE_API_KEY 才會真的呼叫 LLM，沒有 key 時每檔股票都會走
確定性 fallback（旗標留空、維持 Layer2 原始排名），不會中斷執行。

【2026-09-25】這裡不再做 Active Share 預防性排除（不再整檔踢掉跟主動型ETF
重疊過高的候選股，例如2330、2454）——那個判斷權責放錯地方，這個階段還沒配
權重，只能用粗略的二元指標，不管候選股基本面多強都整檔犧牲掉。Active Share
現在完全交給 Allocator 配完權重後，由 Compliance Checker 精確驗證+精確反饋
處理（見 agents/compliance_checker.py、agents/allocator/ 的
apply_active_share_feedback()），詳見 layer3_cutoff.py 的模組說明。

【2026-09-25】目前持有、但沒排進Layer2前40名的股票，只要還有Layer2完整分數
（見 output/layer2_result.csv），會額外一起送進Stage1/Stage2公平評分——取代
舊版「排進前40名才有資格被AI判斷，沒排進去就只能盲目保留或直接清零」的
二選一，見 _load_extra_held_candidates() 與 layer3_cutoff.py 的模組說明。
"""

import csv
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from layer3_cutoff import compute_target_count, select_final_holdings  # noqa: E402
from layer3_stage1 import run_stage1_for_stock  # noqa: E402
from layer3_plain_summary import build_plain_summaries, save_plain_summaries  # noqa: E402
from layer3_stage2 import run_stage2  # noqa: E402
from config import settings  # noqa: E402
from utils.llm.gemini_client import GeminiClient  # noqa: E402
from utils.data.market_data import MarketDataLoader  # noqa: E402

OUTPUT_DIR = Path(__file__).resolve().parent / "output"
CANDIDATES_CSV_PATH = OUTPUT_DIR / "layer2_candidates.csv"
LAYER2_RESULT_PATH = OUTPUT_DIR / "layer2_result.csv"
STAGE1_RESULT_PATH = OUTPUT_DIR / "layer3_stage1_result.json"
STAGE2_RESULT_PATH = OUTPUT_DIR / "layer3_stage2_result.json"
FINAL_SELECTION_PATH = OUTPUT_DIR / "layer3_final_selection.json"


def _read_scored_csv(path: Path) -> list[dict]:
    # encoding="utf-8-sig"：layer2 那幾份 CSV 開頭有 UTF-8 BOM（ef bb bf），
    # 用一般 "utf-8" 讀會讓第一個欄位名變成 "﻿rank" 而不是 "rank"，
    # utf-8-sig 有BOM會自動去掉、沒有BOM也不受影響，兩種情況都安全。
    with open(path, newline="", encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def _load_candidates() -> list[dict]:
    return _read_scored_csv(CANDIDATES_CSV_PATH)


def _load_extra_held_candidates(
    current_holdings: dict, top40_codes: set[str], layer2_result_rows: list[dict]
) -> list[dict]:
    """目前持有、但沒排進Layer2前40名的股票裡，只挑「還有Layer2完整分數」
    的那些額外納入Stage1/Stage2評分——有分數才排得進去算，沒有分數的（例如
    今天連Layer1基本面篩選都沒過）不勉強塞進來評分，讓它走每天Allocator
    「Layer2查無分數→配置0%→自然出清」的既有路徑，不在這裡另外生出一個
    沒有依據的分數。
    """

    layer2_result_by_code = {row["code"]: row for row in layer2_result_rows}
    extra_codes = [
        code for code in current_holdings if code not in top40_codes and code in layer2_result_by_code
    ]
    return [layer2_result_by_code[code] for code in extra_codes]


def _write_candidate_pool(ranked_codes: list[str], layer2_rows_by_code: dict[str, dict]) -> None:
    """把「這次 Layer3 排序過的完整候選池」寫回 data/candidate_pool.json。

    寫全部 ranked_codes（不是裁切後的20-30檔），因為新版 Selector
    (agents/selector.py) 的候補遞補機制需要對候補股也查得到今日市場數據，
    而 orchestrator.py 的 load_market_data_node 是照 candidate_pool.json
    抓資料的範圍，候補池不在這裡面就抓不到當日K/D。
    """

    stocks = [
        {
            "code": code,
            "name": layer2_rows_by_code[code]["name"],
            "sector": layer2_rows_by_code[code]["sector_main"],
        }
        for code in ranked_codes
    ]
    candidate_pool = {
        "_readme": (
            "來源：stock_selection/run_layer3.py 自動產生（Layer1基本面篩選→"
            "Layer2動能/法人籌碼/營收加速度打分→Layer3總經旗標排序後的完整候選"
            "池，不含Active Share排除——那個判斷交給Allocator配完權重後精確"
            "處理，見layer3_cutoff.py模組說明）。不要手動編輯，重跑 run_layer3.py"
            "會覆蓋。sector 欄位取自官方 official_doc/stock_150_list.csv 的"
            "sector_main。"
        ),
        "stocks": stocks,
    }
    settings.CANDIDATE_POOL_PATH.write_text(
        json.dumps(candidate_pool, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def run() -> None:
    top40_candidates = _load_candidates()
    top40_codes = {row["code"] for row in top40_candidates}

    loader = MarketDataLoader()
    current_holdings = loader.load_current_holdings().get("holdings", {})

    layer2_result_rows = _read_scored_csv(LAYER2_RESULT_PATH)
    extra_held_candidates = _load_extra_held_candidates(current_holdings, top40_codes, layer2_result_rows)
    if extra_held_candidates:
        extra_codes = [row["code"] for row in extra_held_candidates]
        print(f"額外納入 {len(extra_held_candidates)} 檔持股評分（不在前40名但還有Layer2分數）：{extra_codes}")

    candidates = top40_candidates + extra_held_candidates
    layer2_rows_by_code = {row["code"]: row for row in candidates}
    gemini_client = GeminiClient(model=settings.GEMINI_SELECTION_MODEL)

    print(f"Stage1：逐檔判斷總經旗標與法說會重點（共 {len(candidates)} 檔）...")
    stage1_results = []
    stage1_source_counts: dict[str, int] = {}
    for row in candidates:
        result = run_stage1_for_stock(row, gemini_client)
        stage1_results.append(result)
        stage1_source_counts[result["source"]] = stage1_source_counts.get(result["source"], 0) + 1
        print(f"  {row['code']} {row['name']}：{result['source']}")

    STAGE1_RESULT_PATH.write_text(
        json.dumps(stage1_results, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Stage1 完成，來源統計：{stage1_source_counts}")

    # Stage1 研判改寫成白話，存起來給每天的 D-Plan 推論用（見 layer3_plain_summary.py）
    plain_summaries = build_plain_summaries(stage1_results)  # 改寫用 lite，不沿用選股模型
    save_plain_summaries(plain_summaries)
    print(f"白話總結完成：{len(plain_summaries)} 檔")

    print("Stage2：跨股票排序...")
    stage2_result = run_stage2(stage1_results, layer2_rows_by_code, gemini_client)
    STAGE2_RESULT_PATH.write_text(
        json.dumps(stage2_result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"Stage2 完成，來源：{stage2_result['source']}")

    ranked_codes = [
        entry["code"]
        for entry in sorted(stage2_result["final_ranking"], key=lambda entry: entry["adjusted_priority"])
    ]

    _write_candidate_pool(ranked_codes, layer2_rows_by_code)
    print(f"已重新產生 data/candidate_pool.json（{len(ranked_codes)} 檔，供新版Selector每日候補遞補使用）")

    stage1_results_by_code = {result["code"]: result for result in stage1_results}
    ranked_stage1_results = [stage1_results_by_code[code] for code in ranked_codes]
    target_count = compute_target_count(ranked_stage1_results)
    print(f"動態目標檔數：{target_count}（風險旗標未被背書抵銷的候選股數量已納入計算）")

    final_result = select_final_holdings(ranked_codes, target_count=target_count)

    final_selection = {
        "selected_codes": final_result["selected_codes"],
        "summary": final_result["summary"],
    }
    FINAL_SELECTION_PATH.write_text(
        json.dumps(final_selection, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(final_result["summary"])


if __name__ == "__main__":
    run()
