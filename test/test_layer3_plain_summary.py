"""stock_selection/layer3_plain_summary.py：Layer3 研判白話改寫的防編造檢查（不連網路、不呼叫 LLM）。"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stock_selection.layer3_plain_summary import needs_plain_summary, validate_plain_summary  # noqa: E402

ROW = {
    "code": "2330",
    "rationale": "台積電法說會大幅上調資本支出至600-640億美元，HPC營收占比達66%，命中『AI伺服器新世代放量出貨』。",
    "earnings_call_highlights": ["Q2 HPC營收占比達66%（季增20%）"],
    "macro_tailwind_flags": ["AI伺服器新世代放量出貨"],
    "macro_risk_flags": [],
}
GOOD_SUMMARY = "台積電 HPC 營收占比達 66%，季增 20%，管理層表示先進製程供需缺口極大，印證 AI 伺服器新世代正在放量出貨。"


def test_valid_rewrite_passes():
    assert validate_plain_summary({"summary": GOOD_SUMMARY, "risk_note": None}, ROW) == (True, "")


def test_internal_terms_rejected():
    """★ 旗標、命中這類內部用語審查人員看不懂，出現就退回重寫。"""

    ok, reason = validate_plain_summary({"summary": GOOD_SUMMARY + "，命中旗標。", "risk_note": None}, ROW)
    assert not ok and "內部用語" in reason


def test_invented_number_rejected():
    """★ 改寫不可以加入原文沒有的數字（防止 LLM 潤飾時編造）。"""

    invented = GOOD_SUMMARY.replace("66%", "72%")
    ok, reason = validate_plain_summary({"summary": invented, "risk_note": None}, ROW)
    assert not ok and "72" in reason


def test_rows_without_material_are_skipped():
    """沒有法說會、也沒有總經因素的股票不改寫，D-Plan 的選股背景直接不寫。"""

    assert not needs_plain_summary({"code": "1101", "rationale": "依規則不自創旗標，故旗標陣列皆留空。"})
    assert needs_plain_summary(ROW)


def test_quarter_labels_are_not_treated_as_invented_numbers():
    """「Q1」只是季度寫法（原文可能寫「第一季」），不算編造；其他數字照樣要在原文裡。"""

    summary = GOOD_SUMMARY + "預期 Q3 營運優於 Q1。"
    assert validate_plain_summary({"summary": summary, "risk_note": None}, ROW) == (True, "")
    ok, _ = validate_plain_summary({"summary": summary.replace("66%", "70%"), "risk_note": None}, ROW)
    assert not ok
