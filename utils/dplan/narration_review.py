"""D-Plan 文字的共用撰寫流程：LLM 寫手 → 第一層規則檢查 → 第二層 LLM 審查員 → 帶原因重寫

個股推論（utils/dplan/inference_narrator.py）與大盤研判（utils/dplan/market_view_narrator.py）共用。
各自只需要提供：寫手 prompt、規則檢查、審查員 prompt；重試迴圈、審查員回覆解析、
數字與內部用語檢查都在這裡，不各寫一份。
"""

import json
import re
from typing import Callable

from config import settings

JUDGE_PASS = "YES"
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
QUARTER_LABEL_PATTERN = re.compile(r"Q[1-4]")
FORBIDDEN_WORD_PATTERN = re.compile(r"\b(?:true|false|null|none)\b", re.IGNORECASE)
CODE_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z]+_[A-Za-z_]+")  # snake_case＝程式欄位名稱


def blackboard_for_prompt(blackboard: dict) -> str:
    """底線開頭的鍵是給規則檢查用的代號，不給 LLM 看。"""

    public = {key: value for key, value in blackboard.items() if not key.startswith("_")}
    return json.dumps(public, ensure_ascii=False, indent=2)


def numbers_in(text: str) -> set[str]:
    return set(NUMBER_PATTERN.findall(QUARTER_LABEL_PATTERN.sub("", text.replace(",", ""))))


def find_invented_numbers(written: str, blackboard: dict) -> list[str]:
    return sorted(numbers_in(written) - numbers_in(blackboard_for_prompt(blackboard)))


def find_internal_terms(written: str, forbidden_terms: tuple[str, ...]) -> list[str]:
    used = [term for term in forbidden_terms if term in written]
    used += FORBIDDEN_WORD_PATTERN.findall(written) + CODE_IDENTIFIER_PATTERN.findall(written)
    return sorted(set(used))


def normalize_text(value) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    return None if text.lower() in ("", "null", "none") else text


def format_feedback(feedback: list[str]) -> str:
    if not feedback:
        return ""
    return "\n【上一版沒有通過審查，請針對以下問題修正後重寫】\n" + "\n".join(f"- {item}" for item in feedback) + "\n"


def parse_judge_verdict(reply_text: str) -> tuple[bool, str]:
    """審查員只能回 YES 或「NO: 原因」；其他格式一律當不通過，避免含糊回覆被當成放行。"""

    text = (reply_text or "").strip()
    if text.upper().rstrip("。.") == JUDGE_PASS:
        return True, ""
    if text.upper().startswith("NO"):
        reason = text[2:].lstrip(" :：").strip()
        return False, reason or "審查員判定不吻合，但沒有說明原因"
    return False, f"審查員回覆格式不符（{text[:80]}）"


def ask_judge(prompt: str, judge_client) -> tuple[bool, str]:
    reply = judge_client.call_agent(prompt, json_mode=False)
    if reply.get("_call_error"):
        return False, f"審查員呼叫失敗：{reply.get('error', '')[:120]}"
    return parse_judge_verdict(reply.get("text", ""))


def write_with_review(
    *,
    fields: tuple[str, ...],
    build_writer_prompt: Callable[[list[str]], str],
    check_rules: Callable[[dict], list[str]],
    build_judge_prompt: Callable[[dict], str],
    writer_client,
    judge_client,
    max_rewrites: int | None = None,
) -> dict:
    """寫 → 規則檢查 → 審查員；不過就把原因當回饋請寫手重寫，最多 max_rewrites 次。

    規則沒過就不呼叫審查員（省一次呼叫）。回傳
    {"narrative": 各欄位文字或 None, "source": "llm"/"fallback", "attempts": 次數, "failures": 每次失敗原因}。
    """

    if max_rewrites is None:
        max_rewrites = settings.INFERENCE_MAX_REWRITES
    failures: list[str] = []
    feedback: list[str] = []
    for attempt in range(1, max_rewrites + 2):
        reply = writer_client.call_agent(build_writer_prompt(feedback), json_mode=True)
        if reply.get("_call_error") or reply.get("_parse_error"):
            problems = [f"寫手輸出無法使用：{str(reply.get('error') or reply.get('raw_text', ''))[:120]}"]
        else:
            narrative = {field: normalize_text(reply.get(field)) for field in fields}
            problems = check_rules(narrative)
            if not problems:
                passed, reason = ask_judge(build_judge_prompt(narrative), judge_client)
                problems = [] if passed else [f"審查員：{reason}"]
        if not problems:
            return {"narrative": narrative, "source": "llm", "attempts": attempt, "failures": failures}
        failures.append("；".join(problems))
        feedback = problems
    return {"narrative": None, "source": "fallback", "attempts": max_rewrites + 1, "failures": failures}
