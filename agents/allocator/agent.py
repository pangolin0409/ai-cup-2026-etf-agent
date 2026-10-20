"""
Allocator Agent：把 Strategist 信號換算成每檔目標配置與委託股數。純程式計算，不呼叫 LLM。

步驟順序：信號配置 → 半導體防禦 → HOLD 閘門 → 反饋 → HOLD 閘門 → 單股上限 → 股數換算。
不做什麼：不判斷風險與合規，只照 Risk／Compliance 的反饋調整（docs/architecture.md §2）。
上游：state 的 signal_analysis、current_holdings、market_data、account_value、candidate_pool。
下游：allocation_plan、allocation_summary、adjustment_history。
"""

from config import settings
from agents.allocator.feedback import apply_pending_feedback
from agents.allocator.orders import build_allocation_plan
from agents.allocator.rules import (
    apply_hold_signal_gate,
    apply_semiconductor_risk_off_adjustment,
    build_signal_allocation,
    enforce_allocation_caps,
)
from agents.allocator.snapshot import PortfolioSnapshot
from agents.allocator.trace import AllocationTrace
from agents.base_agent import BaseAgent
from utils.data.selection_outputs import load_layer2_scores
from utils.runtime.state_manager import PipelineState


def build_adjustment_history(state: PipelineState, risk_off_active: bool) -> dict:
    """這一輪配置套用了哪些反饋、是第幾次重試，給下游與日誌看。"""

    feedback_source = state.get("pending_feedback_source")
    attempt_key = {"risk": "risk_attempt", "compliance": "compliance_attempt"}.get(feedback_source)
    return {
        "initial_allocation": True,
        "risk_adjusted": feedback_source == "risk",
        "compliance_adjusted": feedback_source == "compliance",
        "semiconductor_risk_off_applied": risk_off_active,
        "retry_count": state.get(attempt_key, 0) if attempt_key else 0,
    }


EXTREME_TOTAL_ALLOCATION = 2.5  # 配置合計正常 ≤1；超過 250% 代表計算出錯，不是策略判斷


def build_basic_check(summary: dict) -> dict:
    return {
        "calculation_valid": True,
        "cash_not_negative": summary["final_cash"] >= 0,
        "extreme_values": summary["total_final_allocation"] > EXTREME_TOTAL_ALLOCATION,
        "ready_for_risk_check": True,
    }


class AllocatorAgent(BaseAgent):
    name = "allocator"

    def __init__(self, layer2_scores_loader=load_layer2_scores) -> None:
        """layer2_scores_loader 預設讀正式的 Layer2 分數檔；測試注入假分數用。"""

        self._layer2_scores_loader = layer2_scores_loader

    def run(self, state: PipelineState) -> dict:
        snapshot = PortfolioSnapshot.from_state(state)
        trace = AllocationTrace()  # 逐步記下權重變動，D-Plan 推論據此說明交易原因
        allocation = build_signal_allocation(snapshot, self._layer2_scores_loader(), trace)

        risk_off_active = state.get("semiconductor_risk_off", {}).get("active", False)
        sector_by_code = {c["code"]: c.get("sector", "未分類") for c in state.get("candidate_pool", [])}
        semiconductor_codes_during_risk_off = {
            code for code, sector in sector_by_code.items() if sector == settings.SEMICONDUCTOR_SECTOR_NAME
        } if risk_off_active else set()
        if risk_off_active:
            allocation = apply_semiconductor_risk_off_adjustment(allocation, sector_by_code)
            trace.record("risk_off", allocation)

        # HOLD 閘門跑兩次（#6）：反饋前先跑，補檔數與現金反饋才看得到真實配置；反饋後再跑，攔住加回 HOLD 的錢
        allocation = apply_hold_signal_gate(
            allocation, snapshot, exempt_codes=set(), ineligible_buy_codes=semiconductor_codes_during_risk_off
        )
        trace.record("hold_gate", allocation)
        allocation, stock_count_added_codes = apply_pending_feedback(allocation, state, trace)
        allocation = apply_hold_signal_gate(
            allocation, snapshot, exempt_codes=stock_count_added_codes, ineligible_buy_codes=semiconductor_codes_during_risk_off
        )
        trace.record("hold_gate", allocation)
        allocation = enforce_allocation_caps(allocation)
        trace.record("allocation_cap", allocation)

        allocation_plan, summary = build_allocation_plan(
            allocation, snapshot, state["current_cash"], state["stock_details"], adjustment_trace=trace.adjustments
        )
        return {
            "allocation_plan": allocation_plan,
            "allocation_summary": summary,
            "adjustment_history": build_adjustment_history(state, risk_off_active),
            "basic_check": build_basic_check(summary),
        }
