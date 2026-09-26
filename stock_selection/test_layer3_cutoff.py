"""layer3_cutoff.py 的測試：裁切邏輯是確定性規則，不連網路、不呼叫LLM。

2026-09-25：Active Share 預防性排除（apply_crowdedness_exclusion）已經拔掉，
那個判斷權責改交給 Allocator 配完權重後的精確反饋迴圈（見
agents/compliance_checker.py、agents/allocator.py 的
apply_active_share_feedback()），舊測試一併移除，不留沒人叫的函數測試。
"""

from layer3_cutoff import (
    compute_target_count,
    count_unresolved_risk_flags,
    select_final_holdings,
)


def _stage1_result(code: str, risk_flags: list | None = None, tailwind_flags: list | None = None) -> dict:
    return {
        "code": code,
        "macro_risk_flags": risk_flags or [],
        "macro_tailwind_flags": tailwind_flags or [],
    }


# --- select_final_holdings ---
#
# 2026-09-25：持倉保留的「插隊」邏輯已經拔掉（見 layer3_cutoff.py 模組說明），
# 目前持有、還有Layer2分數的股票，現在在 run_layer3.py 組候選池時就已經跟其他
# 候選股一起公平送進 Stage1/Stage2 排序，這個函數只需要純照排名裁切，不用再
# 特別測試「持股有沒有被塞回來」——那件事現在是 run_layer3.py 那層的責任。


def test_select_final_holdings_caps_at_target_max():
    ranked_codes = [f"S{i:03d}" for i in range(40)]  # 40檔排序好的候選
    result = select_final_holdings(ranked_codes, target_min=20, target_max=30)
    assert len(result["selected_codes"]) == 30
    assert result["selected_codes"] == ranked_codes[:30]


def test_select_final_holdings_pads_up_to_target_min_when_ranked_list_short():
    ranked_codes = [f"S{i:03d}" for i in range(15)]  # 只有15檔候選，不夠20檔下限
    result = select_final_holdings(ranked_codes, target_min=20, target_max=30)
    assert len(result["selected_codes"]) == 15  # 候選池本身不夠，程式不會憑空生出股票
    assert result["selected_codes"] == ranked_codes


def test_select_final_holdings_uses_explicit_target_count_instead_of_target_max():
    ranked_codes = [f"S{i:03d}" for i in range(40)]
    result = select_final_holdings(ranked_codes, target_count=27, target_min=20, target_max=30)
    assert len(result["selected_codes"]) == 27
    assert result["selected_codes"] == ranked_codes[:27]


def test_select_final_holdings_without_target_count_still_defaults_to_target_max():
    """沒有明確指定 target_count 時維持舊行為（舊測試/舊呼叫端不會被這次改動影響）。"""

    ranked_codes = [f"S{i:03d}" for i in range(40)]
    result = select_final_holdings(ranked_codes, target_min=20, target_max=30)
    assert len(result["selected_codes"]) == 30


def test_select_final_holdings_padding_uses_ranked_order_not_holdings():
    """target_min沒湊到時，補的是排名最前面的下一名候選股，不是持股——這個
    函數現在完全不知道有沒有持股這件事。
    """

    ranked_codes = [f"S{i:03d}" for i in range(25)]
    result = select_final_holdings(ranked_codes, target_count=10, target_min=20, target_max=30)
    assert len(result["selected_codes"]) == 20
    assert result["selected_codes"] == ranked_codes[:20]


# --- count_unresolved_risk_flags / compute_target_count ---


def test_count_unresolved_risk_flags_counts_risk_without_tailwind_offset():
    stage1_results = [
        _stage1_result("A", risk_flags=["油價風險"]),  # 命中風險、無背書 -> 算
        _stage1_result("B", risk_flags=["利率風險"], tailwind_flags=["AI放量"]),  # 有背書抵銷 -> 不算
        _stage1_result("C"),  # 完全無風險旗標 -> 不算
        _stage1_result("D", risk_flags=["油價風險"]),  # 命中風險、無背書 -> 算
    ]
    assert count_unresolved_risk_flags(stage1_results) == 2


def test_compute_target_count_subtracts_unresolved_risk_count_from_target_max():
    stage1_results = [
        _stage1_result("A", risk_flags=["油價風險"]),
        _stage1_result("B", risk_flags=["油價風險"]),
        _stage1_result("C", risk_flags=["油價風險"]),
        _stage1_result("D"),
    ]
    # 3檔未被抵銷的風險旗標，target_max=30 -> 30-3=27
    assert compute_target_count(stage1_results, target_min=20, target_max=30) == 27


def test_compute_target_count_never_goes_below_target_min():
    # 風險股多到扣完會低於下限時，夾在target_min，不會因為風險股多就違反合規下限
    stage1_results = [_stage1_result(f"S{i}", risk_flags=["油價風險"]) for i in range(15)]
    assert compute_target_count(stage1_results, target_min=20, target_max=30) == 20


def test_compute_target_count_equals_target_max_when_no_unresolved_risk():
    stage1_results = [_stage1_result("A"), _stage1_result("B", risk_flags=["x"], tailwind_flags=["y"])]
    assert compute_target_count(stage1_results, target_min=20, target_max=30) == 30
