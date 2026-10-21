"""
D-Plan 的推論層：market_view（大盤研判）與 inferences（個股推論）。

regime／stance／posture／標題句由程式決定；logic、counter_evidence 才交給 LLM 寫手，
沒通過驗證就用模板。posture 從實際淨買賣與現金比例反推，不是先驗宣告，
所以不會出現「嘴上防禦、手上激進」（反例 D-Plan_TEAM_043_2026-10-27.json [C9]）。
上游：builder.build_dplan()。下游：inf_id 給 decisions 引用。
"""

import math
from typing import Callable

from config import settings
from utils.dplan.common import (
    ADD, BUY, COUNTER_EVIDENCE_MAX_LENGTH, DPlanInputs, INFERENCE_LOGIC_MAX_LENGTH, SELL_ALL, SHORT_TEXT_MAX_LENGTH, TRIM, _truncate,
)
from utils.dplan.evidence import ObservationIndex
from utils.dplan.orders import classify_decision_action, no_trade_reason
from utils.dplan.inference_narrator import ACTION_LABELS, KEEP, SELL_TYPE_LABELS, build_blackboard, compose_logic
from utils.dplan.market_view_narrator import build_market_blackboard, fallback_market_text
from utils.data.official_universe import load_official_stock_universe
from utils.rules.single_stock_overage import limit_for


def classify_market_regime(market_condition: dict) -> str:
    if market_condition.get("is_large_decline", False):
        return "risk_off"
    if market_condition.get("index_change_pct", 0.0) >= 0.01:
        return "risk_on"
    return "neutral"


# 操作姿態跟著今日委託的實際淨買賣方向走（指南：stance＝「你打算怎麼做」）；
# 從 0050 漲跌推 stance 會出現「姿態寫積極、委託卻淨賣超」的矛盾。
STANCE_BY_EXPOSURE = {"increase": "aggressive", "hold": "neutral", "reduce": "defensive"}
CASH_RANGE_BAND = 0.015  # 圍繞實際現金比例的小緩衝，反映記帳/整股捨入的正常誤差


def determine_net_exposure_intent(allocation_summary: dict, account_value: float) -> str:
    """净買賣方向：|買-賣| <= 2% 淨值 視為 hold，超過就是 increase/reduce（指南定義）。"""

    if account_value <= 0:
        return "hold"
    net = allocation_summary.get("total_buy_cost", 0.0) - allocation_summary.get("total_sell_proceeds", 0.0)
    threshold = 0.02 * account_value
    if net > threshold:
        return "increase"
    if net < -threshold:
        return "reduce"
    return "hold"


def _target_cash_pct_range(cash_ratio: float) -> list[float]:
    # 官方 schema 規定區間每個值都要在 [0, 0.25]。現金合規時上界夾在 CASH_RATIO_MAX，
    # 避免例如現金 24% 加緩衝變成 25.5% 被結構層拒收。
    # 現金已經超標時（多半是 Compliance 重試用完、降級成 FAIL_BUT_PROCEED 放行）
    # 則故意不夾：硬夾會做出「下界 > 上界」的無效區間（2026-09-14 真的發生過），
    # 而且就算夾進去也只是從 schema 拒收變成 C12 拒收。誠實照寫，交給
    # validate_dplan() 擋下來不寫檔。
    upper_cap = settings.CASH_RATIO_MAX if cash_ratio <= settings.CASH_RATIO_MAX else 1.0
    return [
        round(max(cash_ratio - CASH_RANGE_BAND, 0.0), 4),
        round(min(cash_ratio + CASH_RANGE_BAND, upper_cap), 4),
    ]


def build_market_view(
    market_condition: dict,
    market_obs_id: str,
    allocation_summary: dict,
    account_value: float,
    sox_obs_id: str | None = None,
    semiconductor_risk_off: dict | None = None,
    narrator: Callable[[dict], dict] | None = None,
    narration_log: dict | None = None,
) -> dict:
    """regime／stance／posture／現金區間由程式決定；logic、counter_evidence 有 narrator
    （utils/dplan/market_view_narrator.py 的 LLM 寫手＋雙層驗證）且通過驗證就用 LLM 版，否則用黑板組的模板。

    posture 從實際算出來的 allocation_summary 反推，不是先驗宣告——見模組文件開頭說明。
    """

    regime = classify_market_regime(market_condition)
    net_exposure_intent = determine_net_exposure_intent(allocation_summary, account_value)
    stance = STANCE_BY_EXPOSURE[net_exposure_intent]
    target_cash_pct_range = _target_cash_pct_range(allocation_summary.get("cash_ratio", 0.0))
    blackboard = build_market_blackboard(
        market_condition=market_condition,
        semiconductor_risk_off=semiconductor_risk_off or {},
        regime=regime,
        stance=stance,
        net_exposure_intent=net_exposure_intent,
        allocation_summary=allocation_summary,
        target_cash_pct_range=target_cash_pct_range,
    )

    logic, counter_evidence = fallback_market_text(blackboard)
    narration = narrator(blackboard) if narrator else None
    if narration_log is not None and narration:
        narration_log["market_view"] = narration
    if narration and narration["narrative"]:
        logic = narration["narrative"]["logic"]
        counter_evidence = narration["narrative"]["counter_evidence"]

    return {
        "basis_refs": [market_obs_id] + ([sox_obs_id] if sox_obs_id else []),
        "logic": _truncate(logic, INFERENCE_LOGIC_MAX_LENGTH),
        "regime": regime,
        "stance": stance,
        "posture": {
            "net_exposure_intent": net_exposure_intent,
            "target_cash_pct_range": target_cash_pct_range,
        },
        "counter_evidence": _truncate(counter_evidence, COUNTER_EVIDENCE_MAX_LENGTH) if counter_evidence else None,
    }


TELECOM_SWAP_PREFIX = "【半導體risk-off防禦換股】"
BACKFILL_PREFIX = "【本日候補遞補】"


def _selection_background(stock_detail: dict | None, layer3_entry: dict | None) -> str | None:
    """選股背景：Layer3 白話總結（stock_selection/layer3_plain_summary.py）；沒資料就不寫。

    不直接搬 Selector 的 reason：那是 Layer3 LLM 寫給內部看的 rationale，七成是
    「查無法說會資料…旗標陣列留空」的套話，且夾雜內部用語。防禦換股、當日遞補這兩種
    Selector 特殊情況改用白話說明。
    """

    reason = (stock_detail or {}).get("reason") or ""
    notes = []
    if reason.startswith(TELECOM_SWAP_PREFIX):
        notes.append("因半導體防禦輪動換入的電信防禦股")
    if reason.startswith(BACKFILL_PREFIX):
        notes.append("原選股名單有股票被當日安全閥排除，本檔依排名遞補入選")
    if layer3_entry:
        notes.append(layer3_entry["summary"])
    return "；".join(notes) if notes else None


def _fallback_logic(code: str, headline: str | None, background: str | None, stock_obs_id: str) -> str:
    """LLM 不可用或沒通過驗證時的推論 logic：標題句＋選股背景。

    不拼 Strategist 原文：原文滿是程式用語，替換規則維護不完。"""

    parts = [headline] if headline else []
    if background:
        parts.append(f"選股背景：{background}")
    logic = "".join(parts) or f"{code}：無額外選股背景說明，依據 {stock_obs_id} 所列技術指標"
    return _truncate(logic, INFERENCE_LOGIC_MAX_LENGTH)


# 推論只寫「觸發了什麼＋關鍵數字」，不寫內部參數與系統代號（2026-10-14 跟使用者確認的揭露原則）
ADJUSTMENT_REASON_LABELS = {
    "freed_cash": "賣出持股釋出的資金再分配",
    "risk_off": "半導體防禦輪動（費城半導體指數走弱，資金由半導體轉往非半導體持股）",
    "risk_feedback": "風險檢查要求調整",
    "stock_count": "合規要求：持股檔數維持 20–30 檔",
    "cash": "合規要求：現金比例",
    "stock_range": "合規要求：只持有官方 150 檔",
    "active_share": "合規要求：與主動型 ETF 持股保持差異（Active Share）",
    "single_stock_overage": "合規要求：單一個股權重上限",
    "hold_gate": "技術面觀望的持股不加碼，資金轉給買進訊號的股票",
    "buy_lock": "技術面買進訊號的持股不減碼，維持原部位",
    "redistribution": "其他股票受限，資金依選股評分比例重新分配",
    "selector_exclusion": "今日安全閥（超買或連續重挫），不加碼",
    "reentry_cooldown": "全賣後冷卻期內，不買回",
}

# 上限類限制是「煞車」不是「油門」：Allocator 記錄的是最後貼著的那道限制，
# 往同方向的差額其實是其他股票受限後分到的錢；往反方向的差額是被擋住沒走完。
# 所以不列為原因，改在標題句尾說明「停在哪」。
BRAKE_LABELS = {
    "shift_cap": f"單日配置變動不超過 {settings.MAX_DAILY_ALLOCATION_SHIFT_PCT:.0%}",
    "allocation_cap": "單一個股權重上限",
}
BRAKE_PUSH_REASON = "redistribution"

SCORE_TARGET_REASONS = ("selection_score", "confidence")
ACTION_VERBS = {action: ACTION_LABELS[action] for action in (BUY, ADD, TRIM, SELL_ALL)}  # 動作名稱只維護一份
MIN_DRIVER_WEIGHT_GAP = 0.001  # 權重差距小於 0.1% 不列為原因
MAX_DRIVERS = 3


def explain_decision_drivers(
    item: dict, signal: dict | None, current_weight: float, target_weight: float
) -> tuple[list[str], set[str]]:
    """從 Allocator 的逐步紀錄挑出「跟實際動作同方向」的主要原因，回傳 (原因文字, 原因代號)。

    加碼就只挑讓權重變大的步驟、減碼只挑讓權重變小的，所以原因一定對得上動作——
    不會再出現「推論寫續抱、委託卻加碼」。Strategist 賣出訊號一律排第一。
    """

    direction = 1 if target_weight > current_weight else -1
    drivers: list[tuple[float, str, str]] = []
    adjustments = item.get("adjustments", [])

    if signal and signal.get("action") == "SELL" and direction < 0:
        label = SELL_TYPE_LABELS.get(signal.get("sell_type"), "技術面賣出訊號")
        pnl_pct = signal.get("pnl_pct")
        if signal.get("sell_type") == "HARD_STOP_LOSS" and pnl_pct is not None:
            label += f"（目前損益 {pnl_pct:+.1%}）"
        drivers.append((math.inf, label, "signal"))

    score_target = sum(a["delta"] for a in adjustments if a["reason"] in SCORE_TARGET_REASONS)
    if current_weight == 0 and direction > 0:
        drivers.append((math.inf, "列入本週選股名單，依選股評分（動能、法人籌碼、營收成長動能）建立部位", "selection_score"))
    elif (score_target - current_weight) * direction >= MIN_DRIVER_WEIGHT_GAP:
        relation = "高於" if score_target > current_weight else "低於"
        drivers.append(
            (
                abs(score_target - current_weight),
                f"選股評分（動能、法人籌碼、營收成長動能）對應的目標權重 {score_target:.1%}，{relation}目前的 {current_weight:.1%}",
                "selection_score",
            )
        )

    for adjustment in adjustments:
        reason, delta = adjustment["reason"], adjustment["delta"]
        if reason in BRAKE_LABELS:
            reason = BRAKE_PUSH_REASON
        if reason in SCORE_TARGET_REASONS or delta * direction <= 0:
            continue
        if reason == "signal":
            if direction > 0 and signal and signal.get("action") == "BUY":
                drivers.append((abs(delta), f"技術面買進訊號（權重 {delta:+.1%}）", reason))
            continue  # 賣出訊號已經排在第一
        label = ADJUSTMENT_REASON_LABELS.get(reason, reason)
        drivers.append((abs(delta), f"{label}（權重 {delta:+.1%}）", reason))

    drivers.sort(key=lambda driver: driver[0], reverse=True)
    top = drivers[:MAX_DRIVERS]
    return [text for _, text, _ in top], {reason for _, _, reason in top}


def describe_brake(item: dict, current_weight: float, target_weight: float) -> str | None:
    """權重停在上限類限制時，說明停在哪；沒貼著就回 None。見 BRAKE_LABELS。"""

    brake = next(
        (a for a in item.get("adjustments", []) if a["reason"] in BRAKE_LABELS and abs(a["delta"]) >= MIN_DRIVER_WEIGHT_GAP),
        None,
    )
    if brake is None:
        return None
    label = BRAKE_LABELS[brake["reason"]]
    if target_weight > current_weight:
        return f"{label}，加到 {target_weight:.1%} 為止"
    return f"{label}，今天先減到 {target_weight:.1%}"


def _position_weights(code: str, item: dict, market_data: dict, account_value: float) -> tuple[float, float]:
    close = market_data.get(code, {}).get("order_sizing_close") or 0.0
    if not account_value:
        return 0.0, 0.0
    return item["current_holding"] * close / account_value, item["target_shares"] * close / account_value


def build_inferences(
    inputs: DPlanInputs,
    index: ObservationIndex,
    narrator: Callable[[dict[str, dict]], dict[str, dict]] | None = None,
    narration_log: dict | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """回傳 (inferences, inf_id_by_code)。

    conclusion 是程式組的標題句：當天的實際動作（從 allocation_plan 的股數變化反推）、
    張數、權重與 explain_decision_drivers() 挑出的主要原因——全是事實，不交給 LLM。
    原因含半導體防禦輪動時，推論引用 ^SOX 那筆 observation。

    logic / counter_evidence：有 narrator（utils/dplan/inference_narrator.py 的 LLM 寫手＋雙層驗證）
    且該檔通過驗證，就用 LLM 依事實黑板寫的解釋；否則用程式模板（標題句＋選股背景）。
    narration_log 有傳就記下每檔用了哪一版、失敗原因。
    """

    drafts = [
        _draft_inference(f"I{i}", code, inputs, index) for i, code in enumerate(inputs.relevant_codes, start=1)
    ]

    blackboards = {draft["code"]: draft["blackboard"] for draft in drafts if draft["blackboard"]}
    narrations = narrator(blackboards) if narrator and blackboards else {}
    if narration_log is not None:
        narration_log.update(narrations)

    inferences = []
    for draft in drafts:
        inference = draft["inference"]
        narrative = (narrations.get(draft["code"]) or {}).get("narrative")
        if narrative:
            inference["logic"] = _truncate(compose_logic(narrative), INFERENCE_LOGIC_MAX_LENGTH)
            inference["counter_evidence"] = (
                _truncate(narrative["risk_counter"], COUNTER_EVIDENCE_MAX_LENGTH) if narrative.get("risk_counter") else None
            )
        inferences.append(inference)
    return inferences, {draft["code"]: draft["inference"]["inf_id"] for draft in drafts}


def _describe_action(
    code: str, name: str, item: dict, signal: dict | None, current_weight: float, target_weight: float
) -> tuple[str | None, str, list[str], set[str]]:
    """回傳 (動作, 標題句, 原因文字, 原因代號)；股數沒變時動作是 None。"""

    action = classify_decision_action(item["current_holding"], item["target_shares"])
    if action is None:
        reason = no_trade_reason(item)
        headline = f"今日維持 {code} {name} 原持股（權重 {current_weight:.1%}）：{reason}。"
        return None, headline, [reason], set()

    lots = abs(item["target_shares"] - item["current_holding"]) // settings.SHARES_PER_LOT
    drivers, driver_reasons = explain_decision_drivers(item, signal, current_weight, target_weight)
    reasons_text = "；".join(drivers) if drivers else "依今日配置結果調整至目標權重"
    brake = describe_brake(item, current_weight, target_weight)
    if brake:
        reasons_text += f"；{brake}"
    headline = (
        f"今日{ACTION_VERBS[action]} {code} {name} {lots:,} 張，"
        f"權重 {current_weight:.1%} → {target_weight:.1%}。主要原因：{reasons_text}。"
    )
    return action, headline, drivers, driver_reasons


def _base_premise_refs(code: str, inputs: DPlanInputs, index: ObservationIndex) -> list[str]:
    """大盤、個股，有 Layer3 選股背景時再加那筆。"""

    premise_refs = [index.market_obs_id, index.obs_id_by_code[code]]
    if inputs.layer3_entries.get(code) and code in index.layer3_obs_id_by_code:
        premise_refs.append(index.layer3_obs_id_by_code[code])
    return premise_refs


def _draft_inference(inf_id: str, code: str, inputs: DPlanInputs, index: ObservationIndex) -> dict:
    """一檔股票的模板版推論＋給 LLM 寫手的事實黑板（沒有配置結果的股票不建黑板）。"""

    signal = inputs.signal_analysis.get(code)
    confidence = signal.get("confidence", 0.5) if signal else 0.5
    stock_obs_id = index.obs_id_by_code[code]
    layer3_entry = inputs.layer3_entries.get(code)
    premise_refs = _base_premise_refs(code, inputs, index)
    background = _selection_background(inputs.stock_details.get(code), layer3_entry)
    inference = {"inf_id": inf_id, "premise_refs": premise_refs}

    item = inputs.allocation_plan.get(code)
    if item is None:
        fallback_logic = _fallback_logic(code, None, background, stock_obs_id)
        inference.update(logic=fallback_logic, counter_evidence=None, confidence=confidence)
        return {"code": code, "inference": inference, "blackboard": None}

    name = load_official_stock_universe().get(code, {}).get("name", "")
    current_weight, target_weight = _position_weights(code, item, inputs.market_data, inputs.account_value)
    action, headline, drivers, driver_reasons = _describe_action(code, name, item, signal, current_weight, target_weight)
    # 半導體股在防禦期間，黑板會列出 SOX 走勢，LLM 可能拿來寫反方訊號，推論要引用那筆事實
    under_risk_off = bool(inputs.semiconductor_risk_off.get("active")) and code in inputs.semiconductor_codes
    if index.sox_obs_id and ("risk_off" in driver_reasons or under_risk_off):
        premise_refs.append(index.sox_obs_id)

    # 模板版（LLM 沒通過時用）：標題句＋選股背景，反方訊號留空
    inference.update(
        logic=_fallback_logic(code, headline, background, stock_obs_id),
        conclusion=_truncate(headline, SHORT_TEXT_MAX_LENGTH),
        counter_evidence=None,
        confidence=confidence,
    )
    blackboard = build_blackboard(
        code=code,
        name=name,
        action=action or KEEP,
        action_trigger=headline,
        drivers=drivers,
        current_weight=current_weight,
        target_weight=target_weight,
        selection_background=background,
        signal=signal,
        indicators=inputs.market_data.get(code, {}),
        facts=index.facts_by_code.get(code, {}),
        weight_limit=limit_for(code),
        in_weekly_selection=bool(index.facts_by_code.get(code)),  # 只有本週有評分的股票才有 facts
        layer3_risk_note=(layer3_entry or {}).get("risk_note"),
        sox_cumulative_return_pct=inputs.semiconductor_risk_off.get("sox_cumulative_return_pct") if under_risk_off else None,
    )
    return {"code": code, "inference": inference, "blackboard": blackboard}
