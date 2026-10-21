"""
Allocator Agent：讀限制帳，在每檔的上下限內依偏好分錢，再換算成委託股數。純程式計算，不呼叫 LLM。

步驟：偏好（Layer2 × 信心度）→ 退件換成帳本筆 → solver 求解與讓步 → 股數換算（ADR-0013）。
不做什麼：不判斷風險與合規；限制由開工、Selector、Strategist 寫進帳本，這裡只遵守與記錄讓步。
上游：state 的 trade_limits、signal_analysis、current_holdings、market_data、selected_stocks、bench_stocks。
下游：allocation_plan、allocation_summary、adjustment_history，以及 Allocator 新增的帳本筆。
"""

from config import settings
from agents.allocator.feedback import feedback_limits, feedback_targets
from agents.allocator.orders import build_allocation_plan
from agents.allocator.rules import build_preference, record_score_targets
from agents.allocator.snapshot import PortfolioSnapshot
from agents.allocator.solver import STOCK_COUNT_MAX, RelaxationContext, SolveResult, solve_allocation
from agents.allocator.trace import AllocationTrace
from agents.base_agent import BaseAgent
from utils.data.selection_outputs import load_layer2_scores
from utils.rules import trade_limit_writers as writers
from utils.rules.trade_limits import RELAX_KIND, RULE_CASH_MAX, append_limits, binding_limit, effective_bounds, limited_codes
from utils.runtime.state_manager import PipelineState

# 配置貼著哪種限制 → D-Plan 的原因代號（文字見 utils/dplan/reasoning.py ADJUSTMENT_REASON_LABELS）
LIMIT_KIND_REASONS = {
    writers.SINGLE_STOCK_LIMIT: "allocation_cap",
    writers.SHIFT_CAP: "shift_cap",
    writers.REENTRY_COOLDOWN: "reentry_cooldown",
    writers.RISK_OFF_SEMICONDUCTOR: "risk_off",
    writers.TELECOM_FLOOR: "risk_off",
    writers.SELECTOR_EXCLUSION: "selector_exclusion",
    writers.BENCH: "stock_count",
    writers.SELL_SIGNAL: "signal",
    writers.HOLD_NO_ADD: "hold_gate",
    writers.HALF_HOLD_NO_ADD: "hold_gate",
    writers.BUY_LOCK: "buy_lock",
    STOCK_COUNT_MAX: "stock_count",
}
RELAXED_RULE_REASONS = {RULE_CASH_MAX: "cash"}
DEFAULT_RELAXED_REASON = "stock_count"
FREE_REASON = "redistribution"  # 沒貼著任何限制：其他股票受限，依偏好比例分到的錢


def build_adjustment_history(state: PipelineState, risk_off_active: bool, result: SolveResult) -> dict:
    """這一輪配置套用了哪些反饋、是第幾次重試、帳本可不可行、有沒有守不住的規則，給下游與日誌看。"""

    feedback_source = state.get("pending_feedback_source")
    attempt_key = {"risk": "risk_attempt", "compliance": "compliance_attempt"}.get(feedback_source)
    return {
        "initial_allocation": True,
        "risk_adjusted": feedback_source == "risk",
        "compliance_adjusted": feedback_source == "compliance",
        "semiconductor_risk_off_applied": risk_off_active,
        "retry_count": state.get(attempt_key, 0) if attempt_key else 0,
        "trade_limit_feasibility": result.feasibility,
        "unresolved_rules": result.unresolved_rules,
    }


EXTREME_TOTAL_ALLOCATION = 2.5  # 配置合計正常 ≤1；超過 250% 代表計算出錯，不是策略判斷


def build_basic_check(summary: dict) -> dict:
    return {
        "calculation_valid": True,
        "cash_not_negative": summary["final_cash"] >= 0,
        "extreme_values": summary["total_final_allocation"] > EXTREME_TOTAL_ALLOCATION,
        "ready_for_risk_check": True,
    }


def explain_limit_reasons(result: SolveResult, previous: dict) -> dict[str, str]:
    """每檔權重變動的原因：被讓步加碼的寫讓步規則，貼著限制的寫那筆限制，其餘是比例分配。"""

    relaxed_rule_by_code = {
        limit["code"]: limit["for_rule"] for limit in result.ledger if limit["kind"] == RELAX_KIND
    }
    reasons = {}
    for code, value in result.allocation.items():
        if code in relaxed_rule_by_code and value > previous.get(code, 0.0):
            reasons[code] = RELAXED_RULE_REASONS.get(relaxed_rule_by_code[code], DEFAULT_RELAXED_REASON)
            continue
        limit = binding_limit(effective_bounds(result.ledger, code), value)
        reasons[code] = LIMIT_KIND_REASONS.get(limit["kind"], FREE_REASON) if limit else FREE_REASON
    return reasons


def _semiconductor_codes_during_risk_off(state: PipelineState) -> set[str]:
    if not state.get("semiconductor_risk_off", {}).get("active", False):
        return set()
    return {c["code"] for c in state.get("candidate_pool", []) if c.get("sector") == settings.SEMICONDUCTOR_SECTOR_NAME}


def _unresolved_errors(state: PipelineState, result: SolveResult) -> list[str]:
    errors = list(state.get("errors", []))
    if result.unresolved_rules:
        errors.append(f"allocator：讓步後仍守不住 {result.unresolved_rules}，需人工檢查限制帳（ADR-0013）")
    return errors


class AllocatorAgent(BaseAgent):
    name = "allocator"

    def __init__(self, layer2_scores_loader=load_layer2_scores) -> None:
        """layer2_scores_loader 預設讀正式的 Layer2 分數檔；測試注入假分數用。"""

        self._layer2_scores_loader = layer2_scores_loader

    def run(self, state: PipelineState) -> dict:
        snapshot = PortfolioSnapshot.from_state(state)
        context = RelaxationContext.from_state(state)
        previous_ledger = state.get("trade_limits", [])
        ledger = append_limits(previous_ledger, feedback_limits(state))
        solve_codes = [code for code in state["signal_analysis"] if code in limited_codes(ledger)]
        main_codes = [code for code in solve_codes if code in snapshot.signal_analysis]
        risk_off_active = state.get("semiconductor_risk_off", {}).get("active", False)
        semiconductor_codes = _semiconductor_codes_during_risk_off(state)
        layer2_scores = self._layer2_scores_loader()

        trace = AllocationTrace()  # 逐步記下權重變動，D-Plan 推論據此說明交易原因
        record_score_targets(trace, main_codes, state["signal_analysis"], layer2_scores, semiconductor_codes)
        preference = build_preference(solve_codes, main_codes, state["signal_analysis"], layer2_scores, semiconductor_codes)
        result = solve_allocation(preference, ledger, feedback_targets(state), context)
        trace.record_by_code(result.allocation, explain_limit_reasons(result, trace.latest()))

        # 空手候補沒被讓步加錢就不進委託，跟一般配置一樣不出現在 D-Plan
        final_allocation = {code: value for code, value in result.allocation.items() if code in main_codes or value > 0}
        allocation_plan, summary = build_allocation_plan(
            final_allocation, snapshot, state["current_cash"], state["stock_details"], adjustment_trace=trace.adjustments
        )
        return {
            "trade_limits": result.ledger[len(previous_ledger):],
            "allocation_plan": allocation_plan,
            "allocation_summary": summary,
            "adjustment_history": build_adjustment_history(state, risk_off_active, result),
            "basic_check": build_basic_check(summary),
            "errors": _unresolved_errors(state, result),
        }
