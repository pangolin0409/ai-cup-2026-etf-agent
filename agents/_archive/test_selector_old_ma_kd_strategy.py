"""【已封存 2026-09-24】對應 docs/archive/test_cases/01_selector.txt 的 SEL-10 ~ SEL-14，測試舊版
MA/KD+歷史報酬選股策略（classify_signal_strength、select_stocks_by_rules）。

這套策略已被 stock_selection/ 的 Layer1→2→3 取代，見
agents/_archive/selector_old_ma_kd_strategy.py 開頭說明。保留這份測試檔是為
了跟被封存的程式碼一起留紀錄，不會被主測試套件依賴；現役的 SEL-01~SEL-09
（calculate_crowdedness、calculate_credibility_weighted_return、
is_excluded_by_avoidance_rules 這幾個仍在使用的通用工具函數）留在
test/test_selector.py，跟新版 Selector 的測試放一起。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent.parent))  # 讓下面能 import config / agents

from config import settings  # noqa: E402
from agents._archive.selector_old_ma_kd_strategy import (  # noqa: E402
    classify_signal_strength,
    select_stocks_by_rules,
    STRONG,
    MEDIUM,
    WEAK,
)


# SEL-10: 技術面訊號強弱三種分類都要測到
def test_sel10_signal_strength_classification():
    strong = classify_signal_strength(
        ma20=102, ma60=100, k=60, d=50, k_90_percentile=90
    )  # 102 > 100*1.01, K>D, 未超買
    medium = classify_signal_strength(ma20=100.5, ma60=100, k=60, d=50, k_90_percentile=90)
    weak = classify_signal_strength(ma20=99, ma60=100, k=40, d=50, k_90_percentile=90)
    assert strong == STRONG
    assert medium == MEDIUM
    assert weak == WEAK


def _scored_candidate(code, weighted_return, strength=WEAK, score=0.0):
    return {
        "signal_strength": strength,
        "score": score,
        "credibility_weighted_return": weighted_return,
        "sector": "測試",
        "reason": "test",
    }


# SEL-11: 候選股票數量足夠時，正確選出20-30檔
def test_sel11_selects_within_range_sorted_by_return():
    scored = {f"code{i}": _scored_candidate(f"code{i}", 100 - i) for i in range(35)}
    codes = list(scored.keys())
    result = select_stocks_by_rules(scored, codes, {})
    assert settings.SELECTOR_TARGET_MIN <= len(result["selected_stocks"]) <= settings.SELECTOR_TARGET_MAX
    # 前幾名應該是報酬率最高的（code0 最高）
    assert result["selected_stocks"][0] == "code0"


# SEL-12: 候選股票不夠20檔時，系統不能當機
def test_sel12_insufficient_candidates_does_not_crash():
    scored = {f"code{i}": _scored_candidate(f"code{i}", 100 - i) for i in range(15)}
    codes = list(scored.keys())
    result = select_stocks_by_rules(scored, codes, {})
    assert len(result["selected_stocks"]) == 15  # 全選，不會憑空生出更多


# SEL-13: 目前持有的股票要優先保留，減少不必要換股
def test_sel13_held_stock_reserved_even_if_ranked_low():
    scored = {f"code{i}": _scored_candidate(f"code{i}", 100 - i) for i in range(30)}
    codes = list(scored.keys())
    # code28 排名很後面，但目前持有
    current_holdings = {"code28": {"shares": 1000, "avg_cost": 10.0, "holding_days": 3}}
    result = select_stocks_by_rules(scored, codes, current_holdings)
    assert "code28" in result["selected_stocks"]


# SEL-14: 持倉保留的股票如果訊號轉差，不該被硬留
def test_sel14_excluded_held_stock_not_reserved():
    scored = {f"code{i}": _scored_candidate(f"code{i}", 100 - i) for i in range(30)}
    scored["code28"] = {
        "signal_strength": "excluded",
        "exclude_reason": "K值超買",
        "sector": "測試",
    }
    codes = list(scored.keys())
    current_holdings = {"code28": {"shares": 1000, "avg_cost": 10.0, "holding_days": 3}}
    result = select_stocks_by_rules(scored, codes, current_holdings)
    assert "code28" not in result["selected_stocks"]
