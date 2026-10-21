"""
配置偏好（限制帳第 4 級，ADR-0013）：Layer2 分數 × 信心度，半導體防禦時半導體打折。

不做什麼：不套任何上下限（solver.py 依限制帳處理），不換算股數（orders.py）。
上游：AllocatorAgent.run()。
下游：偏好給 solver 分錢；分數目標的逐步紀錄給 D-Plan 說明交易原因。
不變量：偏好與分數目標成正比，solver 只看比例。
"""

from config import settings
from agents.allocator.trace import AllocationTrace


def calculate_layer2_score_weight(code: str, layer2_scores: dict) -> float:
    """權重 = Layer2 score_pct ÷ 100。

    查不到分數的股票（多半是跌出候選池的孤兒持股）給 0：缺資料就不給正面待遇。
    """

    return layer2_scores.get(code, 0.0) / 100.0


def calculate_base_allocation(weights: dict, selected_stocks: list[str]) -> dict[str, float]:
    """基礎配置 = 該檔權重 ÷ 權重合計 × TARGET_INVESTMENT_RATIO。

    沒有權重或權重為負的股票視為 0；全部都是 0 時退回均分。
    """

    relevant_weights = {code: max(weights.get(code, 0.0), 0.0) for code in selected_stocks}
    total_weight = sum(relevant_weights.values())
    if total_weight <= 0:
        # 沒有任何正權重可用時，退回平均分配，避免除以 0
        equal_share = settings.TARGET_INVESTMENT_RATIO / len(selected_stocks) if selected_stocks else 0.0
        return {code: equal_share for code in selected_stocks}
    return {
        code: (weight / total_weight) * settings.TARGET_INVESTMENT_RATIO
        for code, weight in relevant_weights.items()
    }


def apply_confidence_adjustment(base_allocation: dict, confidences: dict) -> dict:
    """信心度調整 = 基礎配置 × (該檔信心度 ÷ 平均信心度)。"""

    if not confidences:
        return dict(base_allocation)
    average_confidence = sum(confidences.values()) / len(confidences)
    if average_confidence == 0:
        return dict(base_allocation)
    return {
        code: allocation * (confidences.get(code, average_confidence) / average_confidence)
        for code, allocation in base_allocation.items()
    }


def apply_semiconductor_discount(allocation: dict, semiconductor_codes: set[str]) -> dict:
    """半導體防禦：半導體偏好 × SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER，合計不變，折掉的依比例給其他股票。

    參數來自 research/semiconductor_risk_off_rebalance_backtest.py 的保守值；
    電信保底、半導體不加碼是限制帳上的筆（trade_limit_writers.py），不在這裡。
    """

    discounted = {
        code: value * (settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER if code in semiconductor_codes else 1.0)
        for code, value in allocation.items()
    }
    discounted_total = sum(discounted.values())
    if discounted_total <= 0:
        return discounted
    rescale = sum(allocation.values()) / discounted_total
    return {code: value * rescale for code, value in discounted.items()}


def record_score_targets(
    trace: AllocationTrace, codes: list[str], signal_analysis: dict, layer2_scores: dict, semiconductor_codes: set[str]
) -> None:
    """把「選股評分 → 信心度 → 半導體防禦」三步的分數目標記進 trace，D-Plan 據此說明目標權重。

    Args:
        codes: 參與一般配置的股票（不含空手候補）。
        semiconductor_codes: 半導體防禦開啟時的半導體股；沒開就是空集合。
    """

    score_weights = {code: calculate_layer2_score_weight(code, layer2_scores) for code in codes}
    allocation = calculate_base_allocation(score_weights, codes)
    trace.record("selection_score", allocation)
    allocation = apply_confidence_adjustment(allocation, {code: signal_analysis[code]["confidence"] for code in codes})
    trace.record("confidence", allocation)
    if semiconductor_codes:
        trace.record("risk_off", apply_semiconductor_discount(allocation, semiconductor_codes))


def build_preference(
    codes: list[str], main_codes: list[str], signal_analysis: dict, layer2_scores: dict, semiconductor_codes: set[str]
) -> dict:
    """偏好 = Layer2 權重 × 信心度 × 半導體折數；只看比例，跟 record_score_targets 的分數目標成正比。

    一般配置的股票（main_codes）全部沒有 Layer2 分數時，退回只看信心度，對應基礎配置的均分。

    Args:
        codes: 求解範圍內所有股票（含空手候補，讓步時才用得到它們的偏好）。
    """

    score_weights = {code: max(calculate_layer2_score_weight(code, layer2_scores), 0.0) for code in codes}
    if not any(score_weights.get(code, 0.0) > 0 for code in main_codes):
        score_weights = {code: 1.0 for code in codes}
    return {
        code: score_weights[code]
        * signal_analysis[code]["confidence"]
        * (settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER if code in semiconductor_codes else 1.0)
        for code in codes
    }
