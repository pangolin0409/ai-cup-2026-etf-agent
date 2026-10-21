"""
Risk Checker、Compliance Checker 退件時，把反饋換成限制帳的筆與求解目標，再交給 solver 重解。

不做什麼：不直接改配置%；檔數、現金不另外補，由 solver 的讓步處理（ADR-0013）。
上游：state 的 pending_feedback_source、risk_assessment、compliance_check、上一輪 allocation_plan。
下游：AllocatorAgent.run() 併進帳本（by＝allocator）與 SolveTargets。
"""

from dataclasses import replace

from config import settings
from agents.allocator.solver import BY_ALLOCATOR, SolveTargets
from utils.rules.single_stock_overage import limit_for
from utils.rules.trade_limits import TIER_COST_NOISE, TIER_OFFICIAL, TIER_SURVIVAL, make_limit
from utils.runtime.state_manager import PipelineState

RISK_FEEDBACK, ACTIVE_SHARE, SINGLE_STOCK_OVERAGE, STOCK_RANGE = (
    "risk_feedback", "active_share", "single_stock_overage", "stock_range"
)
NON_STOCK_RISK_KEYS = ("cash", "stock_count_adjustment")


def _risk_limits(suggested_adjustments: dict) -> list[dict]:
    """Risk 建議的個股權重寫成上限（第 3 級）；不可讓步，否則補現金時又加回去。"""

    return [
        make_limit(code, RISK_FEEDBACK, BY_ALLOCATOR, TIER_COST_NOISE,
                   f"風險檢查建議：{adjustment.get('reason', '降低占比')}", max_weight=adjustment["suggested"])
        for code, adjustment in suggested_adjustments.items()
        if code not in NON_STOCK_RISK_KEYS
    ]


def _compliance_limits(feedback: dict, previous_plan: dict) -> list[dict]:
    """150 檔外、Active Share 重疊、單股超限，各寫成上限。

    Active Share 以上一輪配置 × (1 − ACTIVE_SHARE_TRIM_RATIO) 為上限；重試時帳本保留前一輪的筆，取最小。
    """

    limits = [
        make_limit(code, STOCK_RANGE, BY_ALLOCATOR, TIER_OFFICIAL, "不在官方 150 檔名單", max_weight=0.0)
        for code in feedback.get("stock_range_adjustment", {}).get("out_of_range_codes", [])
    ]
    trim_ratio = settings.ACTIVE_SHARE_TRIM_RATIO
    limits += [
        make_limit(code, ACTIVE_SHARE, BY_ALLOCATOR, TIER_SURVIVAL, f"與主動型 ETF 重疊，降權 {trim_ratio:.0%}",
                   max_weight=previous_plan[code]["final_allocation"] * (1 - trim_ratio))
        for code in feedback.get("active_share_adjustment", {}).get("overlap_codes", [])
        if code in previous_plan
    ]
    target_ratio = settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO
    limits += [
        make_limit(code, SINGLE_STOCK_OVERAGE, BY_ALLOCATOR, TIER_OFFICIAL,
                   f"單股超限，目標壓到上限的 {target_ratio:.0%}", max_weight=limit_for(code) * target_ratio)
        for code in feedback.get("single_stock_overage_adjustment", {}).get("violating_codes", [])
    ]
    return limits


def _raise_stock_count_min(targets: SolveTargets, stock_count_adjustment: dict | None) -> SolveTargets:
    """實際檔數（整股換算後）不到下限時，求解多要差額那麼多檔；超過上限 solver 本來就會砍。"""

    if not stock_count_adjustment:
        return targets
    shortage = settings.SELECTOR_TARGET_MIN - stock_count_adjustment.get("current", settings.SELECTOR_TARGET_MIN)
    if shortage <= 0:
        return targets
    return replace(targets, stock_count_min=targets.stock_count_min + shortage)


def feedback_limits(state: PipelineState) -> list[dict]:
    """這一輪退件要加進帳本的筆；沒有退件就是空的。"""

    source = state.get("pending_feedback_source")
    if source == "risk":
        return _risk_limits(state["risk_assessment"].get("suggested_adjustments", {}))
    if source == "compliance":
        return _compliance_limits(state["compliance_check"].get("feedback_to_allocator", {}), state.get("allocation_plan", {}))
    return []


def feedback_targets(state: PipelineState) -> SolveTargets:
    """退件對求解目標的調整：Risk 要多留現金就降投資目標；Compliance 現金超標就把讓步觸發線拉到它要的目標。"""

    targets = SolveTargets()
    source = state.get("pending_feedback_source")
    if source == "risk":
        adjustments = state["risk_assessment"].get("suggested_adjustments", {})
        if "cash" in adjustments:
            targets = replace(targets, investment_target=min(targets.investment_target, 1 - adjustments["cash"]["suggested"]))
        return _raise_stock_count_min(targets, adjustments.get("stock_count_adjustment"))
    if source == "compliance":
        feedback = state["compliance_check"].get("feedback_to_allocator", {})
        if "cash_adjustment" in feedback:
            targets = replace(targets, cash_relax_trigger=min(targets.cash_relax_trigger, feedback["cash_adjustment"]["target"]))
        return _raise_stock_count_min(targets, feedback.get("stock_count_adjustment"))
    return targets
