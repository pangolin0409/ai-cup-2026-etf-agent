"""
Orchestrator - LangGraph 流程編排

節點與邊的設計見 docs/adr/0001（多 Agent LangGraph 流程）與 prompts/orchestrator.txt 的
Layer 1 / Layer 2 / Layer 3 反饋迴圈說明。

迴圈預算（與 prompts/orchestrator.txt「迴圈計數規則」一致）：
    Layer 1：Risk Checker 最多反饋 2 次、Compliance 最多反饋 2 次
    Layer 2：Selector 重新選股最多 1 次，之後重新獲得一輪 Layer 1 的預算
    Layer 3：Meta Agent 做最終決策，不再調整

實作簡化說明：Allocator 執行完一律固定先回到 risk_checker、再到
compliance_checker（不管這次調整是回應 risk 還是 compliance 的反饋），
理由是 risk_checker 本身就有自己的重試上限，調整後重新算一次風險分數
也合理。副作用是 risk_attempt 計數會把「因合規反饋而重新經過 risk_checker」
也算進去，可能提早用完風險重試預算；但因為兩者都有各自的上限與
「超過上限就直接放行」的保底邏輯，不會造成無窮迴圈，只是重試語意沒有
和 risk / compliance 完全獨立切開。Phase 2 如果要精確區分，可以拆成
allocator_from_risk / allocator_from_compliance 兩個節點。
"""

from langgraph.graph import END, START, StateGraph

from config import settings
from agents.allocator import AllocatorAgent
from agents.compliance_checker import ComplianceCheckerAgent
from agents.meta_agent import MetaAgent
from agents.risk_checker import RiskCheckerAgent
from agents.selector import SelectorAgent
from agents.strategist import StrategistAgent
from utils.data.market_data import MarketDataLoader
from utils.rules.reentry_cooldown import is_in_reentry_cooldown
from utils.rules.trade_limit_writers import current_weights_of, opening_limits
from utils.rules.trade_limits import RULE_STOCK_COUNT_MIN
from utils.runtime.state_manager import PipelineState

# ---------------------------------------------------------------------------
# 功能型節點（非 Agent，負責準備資料 / 銜接迴圈）
# ---------------------------------------------------------------------------


def load_market_data_node(state: PipelineState) -> dict:
    """對應架構圖的 Load Market Data：抓候選池 + 目前持股 + 電信防禦白名單的技術面數據。

    電信白名單不一定在候選池裡，但半導體防禦時 Selector 會換進來；沒行情 Strategist
    就不給信號，換進來也配不到錢。
    """

    loader = MarketDataLoader()
    candidate_codes = [c["code"] for c in state["candidate_pool"]]
    held_codes = list(state["current_holdings"].keys())
    all_codes = sorted(set(candidate_codes) | set(held_codes) | set(settings.TELECOM_DEFENSIVE_WHITELIST))

    market_data = loader.load_market_data(
        all_codes, state["date"], include_trade_date_prices=not state.get("plan_only", False)
    )
    market_condition = loader.load_market_condition(state["date"])

    errors = list(state.get("errors", []))
    if "_errors" in market_data:
        errors.extend(market_data.pop("_errors"))

    return {"market_data": market_data, "market_condition": market_condition, "errors": errors}


def open_trade_limits_node(state: PipelineState) -> dict:
    """限制帳寫入點 ①（ADR-0013）：開工寫單股上限、單日變動上限，以及記憶庫抄回的冷卻期、半導體防禦。

    排在抓行情之後：單日變動上限、防禦不加碼都要用前一日收盤價算目前權重。
    """

    holdings, market_data = state["current_holdings"], state["market_data"]
    weights = current_weights_of(holdings, market_data, state["account_value"])
    universe = sorted({c["code"] for c in state["candidate_pool"]} | set(holdings) | set(settings.TELECOM_DEFENSIVE_WHITELIST))
    tracker = state.get("reentry_cooldown_tracker", {})
    cooldown_codes = {
        code for code in tracker
        if weights.get(code, 0.0) == 0 and is_in_reentry_cooldown(code, tracker, state["date"])
    }
    risk_off_semiconductor_codes = set()
    if state.get("semiconductor_risk_off", {}).get("active", False):
        risk_off_semiconductor_codes = {
            c["code"] for c in state["candidate_pool"] if c.get("sector") == settings.SEMICONDUCTOR_SECTOR_NAME
        }
    return {"trade_limits": opening_limits(universe, weights, cooldown_codes, risk_off_semiconductor_codes)}


def _is_stock_count_unresolved(state: PipelineState) -> bool:
    return RULE_STOCK_COUNT_MIN in state.get("adjustment_history", {}).get("unresolved_rules", [])


def _stock_count_shortfall(state: PipelineState) -> int:
    planned = sum(1 for item in state.get("allocation_plan", {}).values() if item.get("target_shares", 0) > 0)
    return max(settings.SELECTOR_TARGET_MIN - planned, 0)


def prepare_reselection_node(state: PipelineState) -> dict:
    """Layer 2：合規出現 CRITICAL_FAILURE，或 Allocator 讓步後仍不足 20 檔時，重置 Layer 1 的重試預算，回到 Selector。

    檔數不足時記下缺幾檔，Selector 從官方名單多補這麼多檔。缺額是在 Strategist 之後才知道的
    （例：大跌日硬停損出清、防禦期半導體配不到錢），Selector 第一輪看不到。
    """

    shortfall = _stock_count_shortfall(state) if _is_stock_count_unresolved(state) else 0
    issue = (
        f"讓步後持股檔數仍差 {shortfall} 檔，Allocator 調整無法修復" if shortfall
        else "現金為負等關鍵違規，Allocator 調整無法修復"
    )
    feedback_history = list(state.get("feedback_history", []))
    feedback_history.append(
        {
            "iteration": state.get("selector_attempt", 0) + 1,
            "from": "Compliance Checker",
            "to": "Selector",
            "issue": issue,
            "adjustment": "重新選股後，重新走一輪 Risk / Compliance 檢查",
        }
    )
    return {
        "selector_attempt": state.get("selector_attempt", 0) + 1,
        "stock_count_shortfall": shortfall,
        "risk_attempt": 0,
        "compliance_attempt": 0,
        "pending_feedback_source": None,
        "feedback_history": feedback_history,
    }


# ---------------------------------------------------------------------------
# 條件邊
# ---------------------------------------------------------------------------


def decide_after_risk_check(state: PipelineState) -> str:
    next_step = state["risk_assessment"]["next_step"]
    if next_step == "FEEDBACK_TO_ALLOCATOR":
        return "FEEDBACK_TO_ALLOCATOR"
    return "PROCEED_TO_COMPLIANCE"


def decide_after_compliance(state: PipelineState) -> str:
    status = state["compliance_check"]["compliance_status"]

    if status == "PASS" or status == "FAIL_BUT_PROCEED":
        return "PROCEED_TO_META"
    if status == "CRITICAL_FAILURE":
        if state.get("selector_attempt", 0) < 1:
            return "RESELECT_STOCKS"
        return "PROCEED_TO_META"  # 已經重選過一次，不再重試，交給 Meta 降級到現金
    if _is_stock_count_unresolved(state) and state.get("selector_attempt", 0) < 1:
        return "RESELECT_STOCKS"  # Allocator 已讓步到底，重算也補不出股票，要回 Selector 補
    return "FEEDBACK_TO_ALLOCATOR"  # FAIL_WITH_FEEDBACK


# ---------------------------------------------------------------------------
# 組裝 Graph
# ---------------------------------------------------------------------------


def build_orchestrator():
    graph = StateGraph(PipelineState)

    graph.add_node("load_market_data", load_market_data_node)
    graph.add_node("open_trade_limits", open_trade_limits_node)
    graph.add_node("selector", SelectorAgent())
    graph.add_node("strategist", StrategistAgent())
    graph.add_node("allocator", AllocatorAgent())
    graph.add_node("risk_checker", RiskCheckerAgent())
    graph.add_node("compliance_checker", ComplianceCheckerAgent())
    graph.add_node("meta_agent", MetaAgent())
    graph.add_node("prepare_reselection", prepare_reselection_node)

    graph.add_edge(START, "load_market_data")
    graph.add_edge("load_market_data", "open_trade_limits")
    graph.add_edge("open_trade_limits", "selector")
    graph.add_edge("selector", "strategist")
    graph.add_edge("strategist", "allocator")
    graph.add_edge("allocator", "risk_checker")

    graph.add_conditional_edges(
        "risk_checker",
        decide_after_risk_check,
        {
            "FEEDBACK_TO_ALLOCATOR": "allocator",
            "PROCEED_TO_COMPLIANCE": "compliance_checker",
        },
    )

    graph.add_conditional_edges(
        "compliance_checker",
        decide_after_compliance,
        {
            "FEEDBACK_TO_ALLOCATOR": "allocator",
            "RESELECT_STOCKS": "prepare_reselection",
            "PROCEED_TO_META": "meta_agent",
        },
    )

    graph.add_edge("prepare_reselection", "selector")
    graph.add_edge("meta_agent", END)

    return graph.compile()
