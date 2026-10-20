"""D-Plan 個股推論的 LLM 撰寫＋雙層驗證（2026-10-14 黑板模式重構）

問題：原本推論文字是把 Selector／Strategist 的原文和程式模板拼起來，上游各說各話時
（例如技術面喊買、資金配置算出來不動），文字會跟委託數字打架；改寫又得靠越寫越多的
模板和替換規則窮舉。

做法：
1. 黑板（build_blackboard）：每檔股票只整理成一個乾淨的事實字典，上游的長文一律不進來。
   「今日動作」來自資金配置算出的股數變化，是不可推翻的最高事實。
2. 標題句（今日做什麼、張數、權重、主要原因）由程式組，寫進 conclusion——全是事實，不讓 LLM 寫。
3. LLM 寫手只寫三段解釋：選股背景、技術面、反方訊號與衝突調解。
4. 第一層規則檢查（check_narrative_rules）：方向不能違背今日動作、數字只能照抄黑板、
   不能有內部用語、字數；不過就不必浪費審查員的呼叫。
5. 第二層 LLM 審查員：比對文字與黑板，只回 YES 或「NO: 原因」。
6. 任一層不過，把原因當回饋請寫手重寫，最多 INFERENCE_MAX_REWRITES 次；仍不過就回傳
   None，由 utils/dplan/reasoning.py 退回原本的模板文字，確保 D-Plan 一定交得出去。

各檔互相獨立，用執行緒平行處理（narrate_inferences）。
"""

import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from agents.strategist import evaluate_buy_conditions
from config import settings
from utils.narration_review import (  # noqa: F401 - parse_judge_verdict 也從這裡給測試用
    blackboard_for_prompt,
    find_internal_terms,
    find_invented_numbers,
    format_feedback,
    parse_judge_verdict,
    write_with_review,
)

PROMPTS_DIR = Path(__file__).resolve().parent.parent / "prompts"
WRITER_PROMPT_PATH = PROMPTS_DIR / "inference_writer.txt"
JUDGE_PROMPT_PATH = PROMPTS_DIR / "inference_judge.txt"

BUY, ADD, TRIM, SELL_ALL, KEEP = "BUY", "ADD", "TRIM", "SELL_ALL", "KEEP"
ACTION_LABELS = {BUY: "新買進", ADD: "加碼", TRIM: "減碼", SELL_ALL: "出清", KEEP: "維持不動（今日不交易）"}
ACTION_DIRECTION = {BUY: 1, ADD: 1, TRIM: -1, SELL_ALL: -1, KEEP: 0}
SIGNAL_DIRECTION = {"BUY": 1, "SELL": -1, "HOLD": 0}
SIGNAL_LABELS = {"BUY": "買進", "SELL": "賣出", "HOLD": "觀望"}
SELL_TYPE_LABELS = {"HARD_STOP_LOSS": "觸發停損", "OVERBOUGHT": "超買減碼", "TREND_REVERSE": "趨勢反轉減碼"}
BUY_CONDITION_LABELS = {
    "golden_cross_strong": "均線多頭排列",
    "bullish_momentum": "K 值高於 D 值",
    "not_overbought": "未超買（股價未站上布林通道上軌）",
}

# 「今日＋動詞」裡出現的動詞，依方向分組；推論文字裡「今日」後面接的動詞必須跟今日動作同一組
BULLISH_VERBS = ("新買進", "買進", "加碼", "建倉")
BEARISH_VERBS = ("減碼", "出清", "賣出")
HOLD_VERBS = ("觀望", "維持", "不動", "續抱")
ALLOWED_VERBS = {
    BUY: BULLISH_VERBS,
    ADD: BULLISH_VERBS,
    TRIM: BEARISH_VERBS + ("維持", "續抱"),  # 減碼後仍保留部位，「維持部分持股」不算矛盾
    SELL_ALL: BEARISH_VERBS,
    KEEP: HOLD_VERBS,
}
TODAY_VERB_PATTERN = re.compile(
    r"今日(?:採取|決定|選擇|進行|仍|則|先|僅)?(" + "|".join(BULLISH_VERBS + BEARISH_VERBS + HOLD_VERBS) + ")"
)

FORBIDDEN_TERMS = ("黑板", "Allocator", "Strategist", "Layer", "旗標", "系統規則", "依規則", "KEEP")

NARRATIVE_FIELDS = ("stock_background", "technical_view", "risk_counter")
BACKGROUND_MAX_LENGTH = 200
TECHNICAL_VIEW_MIN_LENGTH = 16  # 加上「技術面：」才夠官方 logic 的 20 字下限
TECHNICAL_VIEW_MAX_LENGTH = 250
RISK_COUNTER_MAX_LENGTH = 400
WEIGHT_LIMIT_TOLERANCE = 0.0005  # 宣告權重取整張後可能差一點點，差 0.05% 內視為已到上限


# ---------------------------------------------------------------------------
# 黑板
# ---------------------------------------------------------------------------


def _format_pct(value: float | None, decimals: int = 1, signed: bool = False) -> str | None:
    if value is None:
        return None
    return f"{value:+.{decimals}%}" if signed else f"{value:.{decimals}%}"


def _technical_facts(indicators: dict) -> dict:
    facts = {
        "前日收盤價": indicators.get("order_sizing_close"),
        "20 日均線": indicators.get("MA20"),
        "60 日均線": indicators.get("MA60"),
        "K 值": None if indicators.get("K") is None else f"{indicators['K']:.1f}",
        "D 值": None if indicators.get("D") is None else f"{indicators['D']:.1f}",
        "K 值近期 90 分位": None if indicators.get("K_90_percentile") is None else f"{indicators['K_90_percentile']:.1f}",
        "布林 %B": None if indicators.get("bb_pct_b") is None else f"{indicators['bb_pct_b']:.2f}",
    }
    if all(indicators.get(key) is not None for key in ("MA20", "MA60", "K", "D", "bb_pct_b")):
        for condition, met in evaluate_buy_conditions(indicators).items():
            facts[BUY_CONDITION_LABELS[condition]] = "成立" if met else "不成立"
    return {key: value for key, value in facts.items() if value is not None}


def _strategist_view(signal: dict | None) -> dict | None:
    if not signal or signal.get("action") not in SIGNAL_LABELS:
        return None
    advice = SIGNAL_LABELS[signal["action"]]
    if signal["action"] == "SELL" and signal.get("sell_type") in SELL_TYPE_LABELS:
        advice += f"（{SELL_TYPE_LABELS[signal['sell_type']]}）"
    view = {"技術訊號建議": advice}
    if signal.get("confidence") is not None:
        view["訊號信心度"] = f"{signal['confidence']:.2f}"
    if signal.get("pnl_pct") is not None:
        view["目前持股損益"] = _format_pct(signal["pnl_pct"], signed=True)
    return view


def describe_signal_conflict(action: str, signal: dict | None) -> str | None:
    """技術訊號方向跟今日動作不同時，寫出需要調解的衝突；一致就回 None。"""

    if not signal or signal.get("action") not in SIGNAL_DIRECTION:
        return None
    if SIGNAL_DIRECTION[signal["action"]] == ACTION_DIRECTION[action]:
        return None
    return f"技術訊號建議{SIGNAL_LABELS[signal['action']]}，但今日動作是{ACTION_LABELS[action]}"


def _risk_signals(facts: dict, layer3_risk_note: str | None, sox_cumulative_return_pct: float | None) -> dict:
    signals = {}
    crowdedness = facts.get("crowdedness") or {}
    if crowdedness.get("is_crowded"):
        signals["主動型 ETF 擁擠度"] = (
            f"與 {crowdedness.get('etf_count', 0)} 檔主動型 ETF 前十大重疊，擁擠度 {crowdedness.get('etf_ratio', 0.0):.0%}"
        )
    if layer3_risk_note:
        signals["法說會／展望報告提到的風險"] = layer3_risk_note
    if sox_cumulative_return_pct is not None:
        signals[f"費城半導體指數近 {settings.SOX_LOOKBACK_WINDOW_DAYS} 日漲跌"] = (
            f"{sox_cumulative_return_pct:+.1f}%（半導體類股走弱，啟動防禦輪動）"
        )
    return signals


def build_blackboard(
    *,
    code: str,
    name: str,
    action: str,
    action_trigger: str,
    drivers: list[str],
    current_weight: float,
    target_weight: float,
    selection_background: str | None,
    signal: dict | None,
    indicators: dict,
    facts: dict,
    weight_limit: float,
    in_weekly_selection: bool,
    layer3_risk_note: str | None = None,
    sox_cumulative_return_pct: float | None = None,
) -> dict:
    """一檔股票的事實黑板：寫手和審查員只看這份，上游原文一律不進來。

    單股上限、是否在本週選股名單這兩項是 2026-10-14 逐檔檢查 10/13 漏寫反方訊號後補的：
    加碼到剛好碰上限（集中度）、不在名單卻因容忍區間續抱，黑板沒寫，LLM 就不可能提。
    """

    score = facts.get("layer2_score_pct")
    return {
        "ticker": f"{code} {name}".strip(),
        "actual_action": {
            "今日動作": ACTION_LABELS[action],
            "權重": f"{current_weight:.1%} → {target_weight:.1%}",
            "單股權重上限": f"{weight_limit:.1%}",
            "目標權重已達單股上限": "是" if target_weight >= weight_limit - WEIGHT_LIMIT_TOLERANCE else "否",
            "標題句（已寫好，不要重述）": action_trigger,
            "今日動作的原因": drivers or None,
        },
        "layer3_summary": {
            "是否在本週選股名單": "是" if in_weekly_selection else "否（既有持股，本週未入選）",
            "選股背景": selection_background,
            "選股評分（動能、法人籌碼、營收成長動能）": None if score is None else f"{score:.0f}%",
        },
        "strategist_reason": {**(_strategist_view(signal) or {}), **_technical_facts(indicators)},
        "risk_signals": {
            "反方與風險訊號": _risk_signals(facts, layer3_risk_note, sox_cumulative_return_pct) or None,
            "需要調解的衝突": describe_signal_conflict(action, signal),
        },
        "_action": action,  # 給規則檢查用的代號，送進 prompt 前會拿掉
    }


# ---------------------------------------------------------------------------
# 第一層：規則檢查
# ---------------------------------------------------------------------------


def find_action_contradictions(text: str, action: str) -> list[str]:
    """「今日＋動詞」的動詞跟今日動作方向不同，就是矛盾（例如動作是不動，文字寫今日加碼）。"""

    allowed = ALLOWED_VERBS[action]
    return [
        f"文字寫「今日{verb}」，但今日動作是{ACTION_LABELS[action]}"
        for verb in TODAY_VERB_PATTERN.findall(text)
        if verb not in allowed
    ]


def _check_lengths(narrative: dict, blackboard: dict) -> list[str]:
    problems = []
    background, technical, counter = (narrative.get(k) for k in ("stock_background", "technical_view", "risk_counter"))
    if not technical or len(technical) < TECHNICAL_VIEW_MIN_LENGTH:
        problems.append(f"technical_view 必填，至少 {TECHNICAL_VIEW_MIN_LENGTH} 字")
    elif len(technical) > TECHNICAL_VIEW_MAX_LENGTH:
        problems.append(f"technical_view 超過 {TECHNICAL_VIEW_MAX_LENGTH} 字")
    if background and len(background) > BACKGROUND_MAX_LENGTH:
        problems.append(f"stock_background 超過 {BACKGROUND_MAX_LENGTH} 字")
    if background and not blackboard["layer3_summary"]["選股背景"]:
        problems.append("黑板沒有選股背景，stock_background 必須填 null，不能自己編")
    if counter and len(counter) > RISK_COUNTER_MAX_LENGTH:
        problems.append(f"risk_counter 超過 {RISK_COUNTER_MAX_LENGTH} 字")
    if not counter and blackboard["risk_signals"]["需要調解的衝突"]:
        problems.append("有需要調解的衝突，risk_counter 必須說明為什麼沒有照訊號做")
    return problems


def check_narrative_rules(narrative: dict, blackboard: dict) -> list[str]:
    """回傳不合格原因（空清單＝通過）。"""

    problems = _check_lengths(narrative, blackboard)
    written = "".join(narrative.get(k) or "" for k in NARRATIVE_FIELDS)

    problems.extend(find_action_contradictions(written, blackboard["_action"]))

    used_terms = find_internal_terms(written, FORBIDDEN_TERMS)
    if used_terms:
        problems.append(f"不可以出現內部用語或程式欄位名稱：{used_terms}")

    invented = find_invented_numbers(written, blackboard)
    if invented:
        problems.append(f"出現黑板上沒有的數字：{invented}，數字只能照抄黑板")
    return problems


# ---------------------------------------------------------------------------
# 第二層：LLM 審查員
# ---------------------------------------------------------------------------


def narrative_for_judge(narrative: dict, blackboard: dict) -> str:
    return "\n".join(
        [
            f"標題句：{blackboard['actual_action']['標題句（已寫好，不要重述）']}",
            f"選股背景：{narrative.get('stock_background') or '（無）'}",
            f"技術面：{narrative.get('technical_view') or '（無）'}",
            f"反方訊號與衝突調解：{narrative.get('risk_counter') or '（無）'}",
        ]
    )


def build_judge_prompt(narrative: dict, blackboard: dict) -> str:
    return JUDGE_PROMPT_PATH.read_text(encoding="utf-8").format(
        blackboard=blackboard_for_prompt(blackboard), narrative=narrative_for_judge(narrative, blackboard)
    )


# ---------------------------------------------------------------------------
# 寫手＋重試迴圈
# ---------------------------------------------------------------------------


def build_writer_prompt(blackboard: dict, feedback: list[str]) -> str:
    return WRITER_PROMPT_PATH.read_text(encoding="utf-8").format(
        blackboard=blackboard_for_prompt(blackboard), feedback=format_feedback(feedback)
    )


def narrate_inference(blackboard: dict, writer_client, judge_client, max_rewrites: int | None = None) -> dict:
    """寫一檔推論：寫 → 規則檢查 → 審查員；不過就帶原因重寫（流程見 utils/narration_review.py）。"""

    return write_with_review(
        fields=NARRATIVE_FIELDS,
        build_writer_prompt=lambda feedback: build_writer_prompt(blackboard, feedback),
        check_rules=lambda narrative: check_narrative_rules(narrative, blackboard),
        build_judge_prompt=lambda narrative: build_judge_prompt(narrative, blackboard),
        writer_client=writer_client,
        judge_client=judge_client,
        max_rewrites=max_rewrites,
    )


def narrate_inferences(
    blackboards: dict[str, dict], writer_client, judge_client, max_workers: int | None = None
) -> dict[str, dict]:
    """各檔平行撰寫；單檔出錯（含未預期例外）只讓那檔退回模板，不影響其他檔。"""

    max_workers = max_workers or settings.INFERENCE_NARRATOR_MAX_WORKERS

    def run(code: str) -> tuple[str, dict]:
        try:
            return code, narrate_inference(blackboards[code], writer_client, judge_client)
        except Exception as exc:  # noqa: BLE001 - 單檔失敗退回模板，不能讓整份 D-Plan 交不出去
            return code, {"narrative": None, "source": "fallback", "attempts": 0, "failures": [f"例外：{exc}"]}

    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        return dict(executor.map(run, blackboards))


def compose_logic(narrative: dict) -> str:
    parts = []
    if narrative.get("stock_background"):
        parts.append(f"選股背景：{narrative['stock_background']}")
    parts.append(f"技術面：{narrative['technical_view']}")
    return "；".join(parts)
