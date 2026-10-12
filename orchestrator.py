"""
Orchestrator - LangGraph 流程編排

節點與邊的設計對應 dev_requirement.txt 第 2 節（架構圖）、第 4.4 節
（邊界定義）、第 4.5 節（條件判斷）、以及 prompts/orchestrator.txt 的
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

from agents.allocator import AllocatorAgent
from agents.compliance_checker import ComplianceCheckerAgent
from agents.meta_agent import MetaAgent
from agents.risk_checker import RiskCheckerAgent
from agents.selector import SelectorAgent
from agents.strategist import StrategistAgent
from utils.market_data import MarketDataLoader
from utils.state_manager import PipelineState

# ---------------------------------------------------------------------------
# 功能型節點（非 Agent，負責準備資料 / 銜接迴圈）
# ---------------------------------------------------------------------------


def load_market_data_node(state: PipelineState) -> dict:
    """對應架構圖的 Load Market Data：抓候選池 + 目前持股的技術面數據。"""

    loader = MarketDataLoader()
    candidate_codes = [c["code"] for c in state["candidate_pool"]]
    held_codes = list(state["current_holdings"].keys())
    all_codes = sorted(set(candidate_codes) | set(held_codes))

    market_data = loader.load_market_data(
        all_codes, state["date"], include_trade_date_prices=not state.get("plan_only", False)
    )
    market_condition = loader.load_market_condition(state["date"])

    errors = list(state.get("errors", []))
    if "_errors" in market_data:
        errors.extend(market_data.pop("_errors"))

    return {"market_data": market_data, "market_condition": market_condition, "errors": errors}


def prepare_reselection_node(state: PipelineState) -> dict:
    """Layer 2：合規出現 CRITICAL_FAILURE 時，重置 Layer 1 的重試預算，回到 Selector。"""

    feedback_history = list(state.get("feedback_history", []))
    feedback_history.append(
        {
            "iteration": state.get("selector_attempt", 0) + 1,
            "from": "Compliance Checker",
            "to": "Selector",
            "issue": "現金為負等關鍵違規，Allocator 調整無法修復",
            "adjustment": "重新選股後，重新走一輪 Risk / Compliance 檢查",
        }
    )
    return {
        "selector_attempt": state.get("selector_attempt", 0) + 1,
        "risk_attempt": 0,
        "compliance_attempt": 0,
        "pending_feedback_source": None,
        "feedback_history": feedback_history,
    }


# ---------------------------------------------------------------------------
# 條件邊（對應 dev_requirement.txt 第 4.5 節）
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
    return "FEEDBACK_TO_ALLOCATOR"  # FAIL_WITH_FEEDBACK


# ---------------------------------------------------------------------------
# 組裝 Graph
# ---------------------------------------------------------------------------


def build_orchestrator(selector_agent: SelectorAgent | None = None, allocator_agent: AllocatorAgent | None = None):
    """selector_agent 預設 None 時用正式的Layer3流程；軌道二B組（見
    agents/selector.py 的說明）傳入注入了 build_layer2_only_selection /
    build_layer2_only_backfill_ranking 的 SelectorAgent 實例。

    allocator_agent 預設 None 時讀真實的 layer2_candidates.csv 當配置權重
    來源；軌道二乾淨雙軌（見 run_dual_track.py、agents/allocator.py 的
    AllocatorAgent.__init__ 說明）需要注入自己重建的Layer2分數來源，不然
    候選股大部分會因為「查無Layer2分數」被配0%權重、建不了倉。
    """

    graph = StateGraph(PipelineState)

    graph.add_node("load_market_data", load_market_data_node)
    graph.add_node("selector", selector_agent or SelectorAgent())
    graph.add_node("strategist", StrategistAgent())
    graph.add_node("allocator", allocator_agent or AllocatorAgent())
    graph.add_node("risk_checker", RiskCheckerAgent())
    graph.add_node("compliance_checker", ComplianceCheckerAgent())
    graph.add_node("meta_agent", MetaAgent())
    graph.add_node("prepare_reselection", prepare_reselection_node)

    graph.add_edge(START, "load_market_data")
    graph.add_edge("load_market_data", "selector")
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
