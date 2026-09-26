"""run_layer3.py 的測試：只測 _load_extra_held_candidates()（純函數，不連網路、
不呼叫LLM）。

對應 2026-09-25 的修正：目前持有、但沒排進Layer2前40名的股票，只要還有
Layer2完整分數，就該額外納入Stage1/Stage2公平評分，不是盲目保留或直接清零。
"""

from run_layer3 import _load_extra_held_candidates


def _row(code: str) -> dict:
    return {"code": code, "name": f"股票{code}", "sector_main": "測試業", "score_pct": "50.0"}


def test_extra_held_candidates_includes_held_stock_with_score_outside_top40():
    current_holdings = {"5555": {"shares": 1000}}
    top40_codes = {"1111", "2222"}
    layer2_result_rows = [_row("1111"), _row("2222"), _row("5555")]  # 5555排名沒進前40但還有分數

    result = _load_extra_held_candidates(current_holdings, top40_codes, layer2_result_rows)
    assert [row["code"] for row in result] == ["5555"]


def test_extra_held_candidates_excludes_stock_already_in_top40():
    """已經在前40名的持股不用重複加入，避免Stage1對同一檔股票跑兩次。"""

    current_holdings = {"1111": {"shares": 1000}}
    top40_codes = {"1111", "2222"}
    layer2_result_rows = [_row("1111"), _row("2222")]

    result = _load_extra_held_candidates(current_holdings, top40_codes, layer2_result_rows)
    assert result == []


def test_extra_held_candidates_excludes_stock_with_no_layer2_score():
    """有分數才能排進去算——今天連Layer1基本面篩選都沒過的持股，不勉強塞進來評分。"""

    current_holdings = {"9999": {"shares": 1000}}
    top40_codes = {"1111"}
    layer2_result_rows = [_row("1111")]  # layer2_result裡查不到9999，代表它今天沒有分數

    result = _load_extra_held_candidates(current_holdings, top40_codes, layer2_result_rows)
    assert result == []


def test_extra_held_candidates_empty_holdings_returns_empty():
    result = _load_extra_held_candidates({}, top40_codes=set(), layer2_result_rows=[_row("1111")])
    assert result == []
