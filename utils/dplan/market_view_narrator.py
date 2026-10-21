"""D-Plan 大盤研判（market_view）的事實黑板與 LLM 撰寫（2026-10-14）

regime／stance／posture／現金區間全部由程式決定（utils/dplan/reasoning.py build_market_view），這裡只負責
logic 與 counter_evidence 兩段文字：黑板 → LLM 寫手 → 規則檢查 → LLM 審查員 → 帶原因重寫
（流程見 utils/dplan/narration_review.py）；都不過就用 fallback_market_text() 的模板。

舊版文字的問題：混入「本節 posture 依配置結果反推、不是盤前先驗宣告」這類寫給自己看的說明、
英文代號（neutral）、內部參數（半導體配置乘以 0.x），以及把前一交易日的 0050 寫成「今日漲跌」。
"""

import re
from pathlib import Path

from config import settings
from utils.dplan.common import describe_sox_defense_state
from utils.dplan.narration_review import (
    blackboard_for_prompt,
    find_internal_terms,
    find_invented_numbers,
    format_feedback,
    write_with_review,
)

PROMPTS_DIR = settings.PROJECT_ROOT / "prompts"
WRITER_PROMPT_PATH = PROMPTS_DIR / "market_view_writer.txt"
JUDGE_PROMPT_PATH = PROMPTS_DIR / "market_view_judge.txt"

RISK_ON, NEUTRAL, RISK_OFF = "risk_on", "neutral", "risk_off"
REGIME_LABELS = {RISK_ON: "風險偏好", NEUTRAL: "中性", RISK_OFF: "風險趨避"}
REGIME_MEANINGS = {RISK_ON: "訊號偏多", NEUTRAL: "訊號混雜或無明確方向", RISK_OFF: "訊號偏空"}
STANCE_LABELS = {"aggressive": "積極（提高曝險）", "neutral": "中性（維持既有配置，僅做必要調整）", "defensive": "保守（降低曝險）"}
EXPOSURE_LABELS = {"increase": "淨買超", "hold": "買賣大致持平", "reduce": "淨賣超"}

NARRATIVE_FIELDS = ("logic", "counter_evidence")
LOGIC_MIN_LENGTH, LOGIC_MAX_LENGTH = 60, 600
COUNTER_MAX_LENGTH = 400
FORBIDDEN_TERMS = (
    "黑板", "本節", "先驗", "反推", "Allocator", "posture", "regime", "stance",
    "neutral", "aggressive", "defensive", "increase", "reduce",
)
# 大盤數字是前一交易日的，寫成「今日（台股大盤代理 0050）漲跌」就是時間點錯誤；
# 「今日委託…」講的是今天的委託，不是行情，排除
TODAY_MOVE_PATTERN = re.compile(r"(?:今日|今天|當日)(?!委託)[^，。；]{0,15}?[漲跌]")
YI = 100_000_000  # 億


# ---------------------------------------------------------------------------
# 黑板
# ---------------------------------------------------------------------------


def describe_regime_basis(regime: str, market_condition: dict) -> str:
    """市場走向的依據：寫「觸發了什麼」，不寫內部門檻。"""

    if not market_condition.get("index_data_available", True):
        return "台股大盤代理資料未取得，無法判斷方向，以中性處理"
    if regime == RISK_OFF:
        return "前一交易日 0050 跌幅達大跌日標準"
    if regime == RISK_ON:
        return "前一交易日 0050 明顯上漲"
    return "前一交易日 0050 漲跌幅不大，沒有明確方向"


def _tw_market_facts(market_condition: dict) -> dict:
    if not market_condition.get("index_data_available", True):
        return {"狀態": "資料未取得，以持平處理"}
    return {
        "資料日期": market_condition.get("index_as_of_date"),
        "前一交易日漲跌": f"{market_condition.get('index_change_pct', 0.0):+.2%}",
        "是否達大跌日標準": "是" if market_condition.get("is_large_decline") else "否",
    }


def _sox_facts(semiconductor_risk_off: dict) -> dict | str:
    cumulative_return_pct = semiconductor_risk_off.get("sox_cumulative_return_pct")
    if cumulative_return_pct is None:
        return "資料未取得，今日不判斷半導體防禦"
    defense = describe_sox_defense_state(semiconductor_risk_off)
    if semiconductor_risk_off.get("active"):
        defense += "：調降半導體持股權重，釋出資金轉往非半導體持股"
    return {
        "資料日期（美股）": semiconductor_risk_off.get("sox_as_of_date"),
        f"近 {settings.SOX_LOOKBACK_WINDOW_DAYS} 個交易日累積報酬": f"{cumulative_return_pct:+.2f}%",
        "防禦門檻": f"{settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT:+.1f}%",
        "半導體防禦模式": defense,
    }


def describe_market_conflicts(regime: str, net_exposure_intent: str, semiconductor_risk_off: dict) -> list[str]:
    """訊號彼此方向相反的地方，要在 counter_evidence 交代。"""

    conflicts = []
    if semiconductor_risk_off.get("active") and regime != RISK_OFF:
        conflicts.append(f"費城半導體指數走弱、半導體防禦模式啟動，但台股大盤研判為{REGIME_LABELS[regime]}")
    if regime == RISK_OFF and net_exposure_intent == "increase":
        conflicts.append("台股大盤研判為風險趨避，但今日委託淨買超")
    if regime == RISK_ON and net_exposure_intent == "reduce":
        conflicts.append("台股大盤研判為風險偏好，但今日委託淨賣超")
    return conflicts


def build_market_blackboard(
    *,
    market_condition: dict,
    semiconductor_risk_off: dict,
    regime: str,
    stance: str,
    net_exposure_intent: str,
    allocation_summary: dict,
    target_cash_pct_range: list[float],
) -> dict:
    cash_ratio = allocation_summary.get("cash_ratio", 0.0)
    low, high = target_cash_pct_range
    return {
        "台股大盤代理（0050）": _tw_market_facts(market_condition),
        "費城半導體指數": _sox_facts(semiconductor_risk_off),
        "研判結論（已決定，不可更改）": {
            "市場走向": f"{REGIME_LABELS[regime]}（{REGIME_MEANINGS[regime]}）",
            "市場走向的依據": describe_regime_basis(regime, market_condition),
            "操作姿態": STANCE_LABELS[stance],
            "操作姿態的依據": "依今日委託的淨買賣方向決定（淨買超為積極、持平為中性、淨賣超為保守）",
        },
        "今日委託": {
            "淨買賣方向": EXPOSURE_LABELS[net_exposure_intent],
            "買進金額": f"{allocation_summary.get('total_buy_cost', 0.0) / YI:.2f} 億元",
            "賣出金額": f"{allocation_summary.get('total_sell_proceeds', 0.0) / YI:.2f} 億元",
            "委託後預估現金比例": f"{cash_ratio:.1%}",
            "目標現金區間": f"{low:.1%} ～ {high:.1%}",
            "現金比例是否超過官方上限": (
                f"是，超過官方 {settings.CASH_RATIO_MAX:.0%} 上限" if cash_ratio > settings.CASH_RATIO_MAX else "否"
            ),
        },
        "需要調解的衝突": describe_market_conflicts(regime, net_exposure_intent, semiconductor_risk_off) or None,
    }


# ---------------------------------------------------------------------------
# 模板（LLM 不可用或驗證沒過時用）
# ---------------------------------------------------------------------------


def fallback_market_text(blackboard: dict) -> tuple[str, str | None]:
    """直接從黑板組句：跟 LLM 版看同一份事實，不另外讀上游資料。回傳 (logic, counter_evidence)。"""

    tw_market = blackboard["台股大盤代理（0050）"]
    conclusion = blackboard["研判結論（已決定，不可更改）"]
    orders = blackboard["今日委託"]
    sox = blackboard["費城半導體指數"]

    sentences = []
    if "前一交易日漲跌" in tw_market:
        sentences.append(f"前一交易日（{tw_market['資料日期']}）台股大盤代理 0050 漲跌 {tw_market['前一交易日漲跌']}")
    sentences.append(f"{conclusion['市場走向的依據']}，研判市場{conclusion['市場走向']}")
    if isinstance(sox, dict):
        window = next(key for key in sox if key.startswith("近 "))
        sentences.append(f"費城半導體指數{window} {sox[window]}，半導體防禦模式{sox['半導體防禦模式']}")
    else:
        sentences.append(f"費城半導體指數{sox}")
    sentences.append(
        f"今日委託{orders['淨買賣方向']}（買進 {orders['買進金額']}、賣出 {orders['賣出金額']}），"
        f"委託後預估現金比例 {orders['委託後預估現金比例']}，操作姿態{conclusion['操作姿態']}"
    )
    if orders["現金比例是否超過官方上限"] != "否":
        sentences.append(f"預估現金比例{orders['現金比例是否超過官方上限']}")

    conflicts = blackboard["需要調解的衝突"]
    return "。".join(sentences) + "。", ("；".join(conflicts) if conflicts else None)


# ---------------------------------------------------------------------------
# 規則檢查、審查員、寫手
# ---------------------------------------------------------------------------


def check_market_rules(narrative: dict, blackboard: dict) -> list[str]:
    problems = []
    logic, counter = narrative.get("logic"), narrative.get("counter_evidence")
    if not logic or not LOGIC_MIN_LENGTH <= len(logic) <= LOGIC_MAX_LENGTH:
        problems.append(f"logic 必填，{LOGIC_MIN_LENGTH}～{LOGIC_MAX_LENGTH} 字")
    if counter and len(counter) > COUNTER_MAX_LENGTH:
        problems.append(f"counter_evidence 超過 {COUNTER_MAX_LENGTH} 字")
    if not counter and blackboard["需要調解的衝突"]:
        problems.append("有需要調解的衝突，counter_evidence 必須說明")

    written = (logic or "") + (counter or "")
    if TODAY_MOVE_PATTERN.search(written):
        problems.append("大盤數字是前一交易日的資料，不能寫成今日／當日漲跌")
    used_terms = find_internal_terms(written, FORBIDDEN_TERMS)
    if used_terms:
        problems.append(f"不可以出現內部用語或英文代號：{used_terms}")
    invented = find_invented_numbers(written, blackboard)
    if invented:
        problems.append(f"出現黑板上沒有的數字：{invented}，數字只能照抄黑板")
    return problems


def build_writer_prompt(blackboard: dict, feedback: list[str]) -> str:
    return WRITER_PROMPT_PATH.read_text(encoding="utf-8").format(
        blackboard=blackboard_for_prompt(blackboard), feedback=format_feedback(feedback)
    )


def build_judge_prompt(narrative: dict, blackboard: dict) -> str:
    text = f"市場研判：{narrative.get('logic') or '（無）'}\n反方訊號：{narrative.get('counter_evidence') or '（無）'}"
    return JUDGE_PROMPT_PATH.read_text(encoding="utf-8").format(
        blackboard=blackboard_for_prompt(blackboard), narrative=text
    )


def narrate_market_view(blackboard: dict, writer_client, judge_client, max_rewrites: int | None = None) -> dict:
    return write_with_review(
        fields=NARRATIVE_FIELDS,
        build_writer_prompt=lambda feedback: build_writer_prompt(blackboard, feedback),
        check_rules=lambda narrative: check_market_rules(narrative, blackboard),
        build_judge_prompt=lambda narrative: build_judge_prompt(narrative, blackboard),
        writer_client=writer_client,
        judge_client=judge_client,
        max_rewrites=max_rewrites,
    )
