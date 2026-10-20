"""
Layer3 Stage2 - 跨股票排序

Stage1 已經針對每檔候選股各自獨立判斷過總經旗標與法說會重點，這裡只呼叫
一次 LLM，把全部 Stage1 結果 + Layer2 排名/score_pct 一次餵進去，請它輸出
「這些股票放一起該怎麼排」的最終優先順序。輸入在這個階段已經是精簡過的
結構化摘要（不是法說會全文），所以只需要一次呼叫，不會像 Stage1 那樣要
逐檔跑。
"""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 讓下面能 import 主線 pipeline 的 utils

from utils.llm.gemini_client import GeminiClient  # noqa: E402
from utils.llm.prompt_loader import load_prompt_text  # noqa: E402

STAGE2_PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "layer3_stage2.txt"


def _merge_stage1_with_layer2(stage1_results: list[dict], layer2_rows_by_code: dict[str, dict]) -> list[dict]:
    """把 Stage1 的旗標判斷跟 Layer2 的排名/score_pct 合併成單一份給 Stage2 看的摘要。"""

    merged = []
    for stage1_result in stage1_results:
        code = stage1_result["code"]
        layer2_row = layer2_rows_by_code[code]
        merged.append(
            {
                "code": code,
                "name": stage1_result["name"],
                "layer2_rank": int(layer2_row["rank"]),
                "layer2_score_pct": float(layer2_row["score_pct"]),
                "macro_risk_flags": stage1_result["macro_risk_flags"],
                "macro_tailwind_flags": stage1_result["macro_tailwind_flags"],
                "earnings_call_highlights": stage1_result["earnings_call_highlights"],
                "rationale": stage1_result["rationale"],
            }
        )
    return merged


def build_stage2_prompt(stage1_results: list[dict], layer2_rows_by_code: dict[str, dict]) -> str:
    """組出送給 Gemini 的完整 Stage2 prompt：base prompt + 全部候選股的合併摘要。"""

    base_prompt = load_prompt_text(str(STAGE2_PROMPT_PATH))
    merged_candidates = _merge_stage1_with_layer2(stage1_results, layer2_rows_by_code)
    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】\n"
        f"{json.dumps(merged_candidates, ensure_ascii=False, indent=2)}\n\n"
        "請依照上面的排序原則，輸出符合【輸出 JSON】格式的最終排序結果。"
    )


def validate_stage2_output(result: dict, expected_codes: set[str]) -> tuple[bool, str]:
    final_ranking = result.get("final_ranking")
    if not isinstance(final_ranking, list) or not final_ranking:
        return False, "final_ranking 必須是非空陣列"

    ranking_codes = [entry.get("code") for entry in final_ranking]
    if set(ranking_codes) != expected_codes:
        missing = expected_codes - set(ranking_codes)
        unknown = set(ranking_codes) - expected_codes
        return False, f"final_ranking 的代碼跟候選池不一致：缺少 {missing or '無'}，多出 {unknown or '無'}"
    if len(ranking_codes) != len(set(ranking_codes)):
        return False, "final_ranking 裡有重複的代碼"

    priorities = [entry.get("adjusted_priority") for entry in final_ranking]
    expected_priorities = set(range(1, len(final_ranking) + 1))
    if set(priorities) != expected_priorities:
        return False, f"adjusted_priority 必須是 1 到 {len(final_ranking)} 的完整排列，不能有缺漏或重複"

    if not isinstance(result.get("portfolio_level_notes"), str):
        return False, "portfolio_level_notes 必須是字串"

    return True, ""


def build_stage2_fallback(stage1_results: list[dict], layer2_rows_by_code: dict[str, dict]) -> dict:
    """LLM 不可用時的確定性保底：直接維持 Layer2 原始排名，不做旗標調整。"""

    ordered_codes = sorted(
        (result["code"] for result in stage1_results),
        key=lambda code: int(layer2_rows_by_code[code]["rank"]),
    )
    final_ranking = [
        {
            "code": code,
            "adjusted_priority": priority,
            "note": "LLM不可用，維持Layer2原始排名，未套用總經旗標調整",
        }
        for priority, code in enumerate(ordered_codes, start=1)
    ]
    return {
        "final_ranking": final_ranking,
        "portfolio_level_notes": "LLM不可用，本次排序為Layer2原始量化排名，未經Stage2跨股票旗標判斷。",
    }


def run_stage2(
    stage1_results: list[dict], layer2_rows_by_code: dict[str, dict], gemini_client: GeminiClient
) -> dict:
    """跑完整 Stage2：組 prompt → 呼叫 LLM（含格式糾正重試）→ 保底。

    Returns:
        Stage2 輸出 dict，多加一個 "source" 欄位（"llm" / "fallback_*"）。
    """

    expected_codes = {result["code"] for result in stage1_results}
    prompt = build_stage2_prompt(stage1_results, layer2_rows_by_code)
    fallback_fn = lambda: build_stage2_fallback(stage1_results, layer2_rows_by_code)  # noqa: E731
    schema_validator = lambda result: validate_stage2_output(result, expected_codes)  # noqa: E731

    result, source = gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)
    return {**result, "source": source}
