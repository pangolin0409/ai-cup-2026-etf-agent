"""layer3_stage2.py 的測試：只測純函數（prompt組裝、格式驗證、fallback），不呼叫真的LLM。"""

from layer3_stage2 import (
    build_stage2_fallback,
    build_stage2_prompt,
    validate_stage2_output,
)


def _stage1_result(code: str, name: str = "測試股", **overrides) -> dict:
    result = {
        "code": code,
        "name": name,
        "macro_risk_flags": [],
        "macro_tailwind_flags": [],
        "earnings_call_highlights": [],
        "rationale": "無特殊命中",
        "source": "llm",
    }
    result.update(overrides)
    return result


def _layer2_row(code: str, rank: str, score_pct: str) -> dict:
    return {"code": code, "rank": rank, "score_pct": score_pct}


# --- validate_stage2_output ---


def test_validate_stage2_output_accepts_complete_permutation():
    result = {
        "final_ranking": [
            {"code": "A", "adjusted_priority": 2, "note": "x"},
            {"code": "B", "adjusted_priority": 1, "note": "x"},
        ],
        "portfolio_level_notes": "ok",
    }
    is_valid, error = validate_stage2_output(result, {"A", "B"})
    assert is_valid
    assert error == ""


def test_validate_stage2_output_rejects_missing_code():
    result = {
        "final_ranking": [{"code": "A", "adjusted_priority": 1, "note": "x"}],
        "portfolio_level_notes": "ok",
    }
    is_valid, error = validate_stage2_output(result, {"A", "B"})
    assert not is_valid
    assert "B" in error


def test_validate_stage2_output_rejects_unknown_code():
    result = {
        "final_ranking": [
            {"code": "A", "adjusted_priority": 1, "note": "x"},
            {"code": "C", "adjusted_priority": 2, "note": "x"},
        ],
        "portfolio_level_notes": "ok",
    }
    is_valid, error = validate_stage2_output(result, {"A"})
    assert not is_valid


def test_validate_stage2_output_rejects_duplicate_priority():
    result = {
        "final_ranking": [
            {"code": "A", "adjusted_priority": 1, "note": "x"},
            {"code": "B", "adjusted_priority": 1, "note": "x"},
        ],
        "portfolio_level_notes": "ok",
    }
    is_valid, error = validate_stage2_output(result, {"A", "B"})
    assert not is_valid
    assert "adjusted_priority" in error


def test_validate_stage2_output_rejects_non_contiguous_priority():
    result = {
        "final_ranking": [
            {"code": "A", "adjusted_priority": 1, "note": "x"},
            {"code": "B", "adjusted_priority": 5, "note": "x"},
        ],
        "portfolio_level_notes": "ok",
    }
    is_valid, error = validate_stage2_output(result, {"A", "B"})
    assert not is_valid


# --- build_stage2_fallback ---


def test_build_stage2_fallback_preserves_layer2_rank_order():
    stage1_results = [_stage1_result("B"), _stage1_result("A"), _stage1_result("C")]
    layer2_rows_by_code = {
        "A": _layer2_row("A", rank="1", score_pct="100.0"),
        "B": _layer2_row("B", rank="3", score_pct="70.0"),
        "C": _layer2_row("C", rank="2", score_pct="85.0"),
    }
    fallback = build_stage2_fallback(stage1_results, layer2_rows_by_code)
    ordered_codes = [entry["code"] for entry in fallback["final_ranking"]]
    assert ordered_codes == ["A", "C", "B"]  # 依 layer2 rank 由小到大
    priorities = [entry["adjusted_priority"] for entry in fallback["final_ranking"]]
    assert priorities == [1, 2, 3]


# --- build_stage2_prompt（整合，確認組得起來） ---


def test_build_stage2_prompt_includes_all_candidate_codes():
    stage1_results = [_stage1_result("2317", name="鴻海"), _stage1_result("2303", name="聯電")]
    layer2_rows_by_code = {
        "2317": _layer2_row("2317", rank="40", score_pct="55.0"),
        "2303": _layer2_row("2303", rank="7", score_pct="100.0"),
    }
    prompt = build_stage2_prompt(stage1_results, layer2_rows_by_code)
    assert "2317" in prompt
    assert "2303" in prompt
    assert "鴻海" in prompt
