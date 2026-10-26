"""
輸出驗證

每個函數只驗證一件事，回傳 (是否通過, 問題說明)，方便 Agent 在
__call__ 裡把沒通過的訊息塞進 state['errors']。
"""

VALID_ACTIONS = {"BUY", "HOLD", "SELL"}


def validate_signal_action(action: str) -> tuple[bool, str]:
    if action in VALID_ACTIONS:
        return True, ""
    return False, f"訊號 '{action}' 不是有效的 BUY/HOLD/SELL"


def validate_confidence(confidence: float) -> tuple[bool, str]:
    if 0.0 <= confidence <= 1.0:
        return True, ""
    return False, f"信心度 {confidence} 不在 0-1 之間"


# ---------------------------------------------------------------------------
# LLM 決策的 schema 驗證（給 GeminiClient.call_with_guardrail 用）
#
# 這裡驗證的不是「決策做得好不好」（那是 LLM 的判斷空間），而是「格式有沒有
# 壞掉、有沒有超出物理上合理的範圍、有沒有臆造不存在的股票代碼」。凡是會讓
# 下一個節點直接崩潰或違反硬性規則的輸出，都在這裡擋下來，逼它重寫或退回
# 確定性規則邏輯。
# ---------------------------------------------------------------------------


def validate_strategist_llm_output(result: dict, expected_codes: set[str]) -> tuple[bool, str]:
    signal_analysis = result.get("signal_analysis")
    if not isinstance(signal_analysis, dict):
        return False, "signal_analysis 必須是物件"

    missing_codes = expected_codes - set(signal_analysis.keys())
    if missing_codes:
        return False, f"以下股票缺少交易訊號：{sorted(missing_codes)}"

    for code, signal in signal_analysis.items():
        if not isinstance(signal, dict):
            return False, f"{code} 的訊號必須是物件"
        action_ok, action_error = validate_signal_action(signal.get("action", ""))
        if not action_ok:
            return False, f"{code}: {action_error}"
        confidence_ok, confidence_error = validate_confidence(signal.get("confidence", -1))
        if not confidence_ok:
            return False, f"{code}: {confidence_error}"
        if not signal.get("reasoning"):
            return False, f"{code} 缺少 reasoning 文字"

    return True, ""


# validate_allocator_llm_output 已移除：Allocator 收回所有 LLM 呼叫（含加減股票的
# 判斷），改用 agents/allocator/solver.py 依限制帳求解的純規則運算，
# 不再需要對 LLM 輸出做 schema 驗證。


NARRATIVE_REQUIRED_FIELDS = (
    "decision_summary_narrative",
    "risk_narrative",
    "compliance_narrative",
    "warnings_narrative",
)
MIN_NARRATIVE_LENGTH = 20  # 字元數下限，避免「一兩句話帶過」（用字數粗略擋，不是語意檢查）


def validate_meta_narrative_llm_output(result: dict, required_facts: dict[str, str]) -> tuple[bool, str]:
    """檢查 Meta Agent 報告書敘述段落的格式，以及關鍵數字/狀態代碼有沒有正確出現。

    Args:
        result: LLM 回傳的 dict，預期含 NARRATIVE_REQUIRED_FIELDS 四個欄位。
        required_facts: {說明用的標籤: 必須出現在敘述文字裡的字串}，
            例如 {"final_decision.status": "ACCEPT_WITH_COMPLIANCE_WARNING"}。
            只要求「整份四段合起來」有出現過，不硬性規定要出現在哪一段。
    """

    missing_fields = [field for field in NARRATIVE_REQUIRED_FIELDS if not result.get(field)]
    if missing_fields:
        return False, f"缺少必要欄位：{missing_fields}"

    too_short = [
        field for field in NARRATIVE_REQUIRED_FIELDS if len(str(result[field])) < MIN_NARRATIVE_LENGTH
    ]
    if too_short:
        return False, f"以下段落太短，不能只有一兩句話帶過：{too_short}"

    combined_text = " ".join(str(result[field]) for field in NARRATIVE_REQUIRED_FIELDS)
    missing_facts = [label for label, fact in required_facts.items() if str(fact) not in combined_text]
    if missing_facts:
        return False, f"敘述文字裡沒有正確提到這些關鍵事實：{missing_facts}"

    return True, ""
