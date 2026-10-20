"""
Risk Checker、Compliance Checker 退回時的配置調整：個股權重、檔數、現金、Active Share、單股超限。

不做什麼：不判斷是否違規，只照上游給的 feedback 調整。
上游：state 的 pending_feedback_source、risk_assessment、compliance_check。
下游：回傳補檔數加進來的股票，HOLD 閘門不砍。
"""

from config import settings
from agents.allocator.distribution import fill_pool_largest_first
from agents.allocator.trace import AllocationTrace
from agents.selector import calculate_selection_score
from utils.single_stock_overage import limit_for
from utils.state_manager import PipelineState


STOCK_LIST_STARTER_ALLOCATION = settings.OTHER_STOCK_ALLOCATION_LIMIT * 0.3  # 新加入股票的起始配置，避免一次拉高風險


SECTOR_CONCENTRATION_PENALTY_WEIGHT = 100  # 產業占比每 1% 換算成的得分扣分，數字越大越鼓勵分散


def apply_risk_feedback(allocation: dict, suggested_adjustments: dict) -> dict:
    """讀取 Risk Checker 的 suggested_adjustments，覆寫受影響股票的配置（步驟 4）。"""

    adjusted = dict(allocation)
    for code, adjustment in suggested_adjustments.items():
        if code in ("cash", "stock_count_adjustment"):
            continue  # 現金另外在 apply_cash_feedback 處理，檔數另外在 decide_stock_list_by_rules 處理
        if code in adjusted:
            adjusted[code] = adjustment["suggested"]
    return adjusted


def apply_stock_list_changes(allocation: dict, stocks_to_add: list[str], stocks_to_remove: list[str]) -> dict:
    """把「要加入/移除哪些股票」的決定套用到配置上：加入給起始配置、移除配置歸零。

    移除故意設成 0.0，不是直接把 key 從 dict 裡刪掉（2026-09-21 發現的真實 bug：
    直接刪掉的話，如果這檔股票目前真的有持股，build_allocation_plan() 根本不會
    幫它算 target_shares，等於完全不會產生賣出委託——決策上說要移除，實際上
    卻永遠賣不掉，一直留在持倉裡。設成 0.0 才會讓 target_shares 正確算成 0，
    產生真正的 SELL 委託；沒有持股的候選股被移除時，也只是多一筆無影響的
    HOLD 記錄，不會有副作用。
    """

    adjusted = dict(allocation)
    for code in stocks_to_remove:
        adjusted[code] = 0.0
    for code in stocks_to_add:
        adjusted[code] = STOCK_LIST_STARTER_ALLOCATION
    return adjusted


def _compute_sector_totals(allocation: dict, stock_sectors: dict) -> dict[str, float]:
    sector_totals: dict[str, float] = {}
    for code, value in allocation.items():
        sector = stock_sectors.get(code, "未分類")
        sector_totals[sector] = sector_totals.get(sector, 0.0) + value
    return sector_totals


def _describe_addable_candidates(candidate_pool: list[dict], already_selected: set[str], market_data: dict) -> dict:
    """還沒被選中、可以考慮加入的候選股，附上技術面分數（重用 Selector 的計分公式）。"""

    candidates = {}
    for candidate in candidate_pool:
        code = candidate["code"]
        if code in already_selected:
            continue
        indicators = market_data.get(code)
        if not indicators:
            continue
        score = calculate_selection_score(
            indicators["MA20"], indicators["MA60"], indicators["K"], indicators["D"]
        )
        candidates[code] = {"sector": candidate.get("sector", "未分類"), "score": score}
    return candidates


def decide_stock_list_by_rules(
    stock_count_adjustment: dict, allocation: dict, candidate_pool: list[dict], market_data: dict
) -> dict:
    """依 score 挑要加入的股票，並用產業分散度當調整因子；移除時優先砍配置最低、
    且產業占比偏高的股票。不是單純字母排序，是真的考慮技術面強弱和產業集中度。
    """

    stock_sectors = {c["code"]: c.get("sector", "未分類") for c in candidate_pool}
    # 檔數只算配置 > 0 的股票，跟 Compliance check_stock_count() 算 target_shares > 0 一致。
    # 2026-10-18（#6）：原本用 len(allocation)，連配置 0% 的股票（SELL 出清、HOLD 閘門歸零）
    # 都算進去——合規說只剩 19 檔，這裡卻算成不缺，重試 2 次都沒補，回放 10/16 實測。
    held_codes = [code for code, weight in allocation.items() if weight > 0]
    current_count = len(held_codes)

    if current_count > settings.SELECTOR_TARGET_MAX:
        excess = current_count - settings.SELECTOR_TARGET_MAX
        sector_totals = _compute_sector_totals(allocation, stock_sectors)
        # 配置比例低的優先移除；比例相近時，該股票所屬產業占比越高的越優先移除（鼓勵分散）
        removal_ranking = sorted(
            held_codes,
            key=lambda c: (allocation[c], -sector_totals.get(stock_sectors.get(c, "未分類"), 0.0)),
        )
        return {"stocks_to_add": [], "stocks_to_remove": removal_ranking[:excess]}

    shortage = max(settings.SELECTOR_TARGET_MIN - current_count, 0)
    already_selected = set(held_codes)  # 配置 0% 的股票也可以再補回來
    addable_candidates = _describe_addable_candidates(candidate_pool, already_selected, market_data)
    sector_totals = _compute_sector_totals(allocation, stock_sectors)

    def diversification_adjusted_score(code: str) -> float:
        sector = addable_candidates[code]["sector"]
        # 該產業目前占比越高，分數扣越多，鼓勵補進還沒過重的產業
        sector_penalty = sector_totals.get(sector, 0.0) * SECTOR_CONCENTRATION_PENALTY_WEIGHT
        return addable_candidates[code]["score"] - sector_penalty

    ranked_candidates = sorted(addable_candidates, key=diversification_adjusted_score, reverse=True)
    return {"stocks_to_add": ranked_candidates[:shortage], "stocks_to_remove": []}


def apply_cash_feedback(allocation: dict, cash_adjustment: dict) -> dict:
    """現金調整：現金不足時優先減少占比最高的股票（allocator.txt【現金管理】原文）；
    現金太多時反過來優先加碼占比最高的股票（受單股上限限制），兩個方向都是先動
    「已經最有信心」的部位，不是齊頭式等比例調整。

    這個雙向邏輯之前只做了「現金不足要減碼」這一半，「現金太多要加碼」被當成
    no-op 直接跳過（見 `if amount_to_trim <= 0: return`）——第一次有持倉延續到
    第二天、Strategist 賣出訊號讓現金比例衝到 25% 上限以上時才發現：這個分支
    連跑 3 次重試 cash_ratio 都紋風不動，因為根本沒有程式碼路徑會真的加碼。
    """

    adjusted = dict(allocation)
    target_cash_ratio = cash_adjustment.get("target", settings.CASH_SAFETY_TARGET_MID)
    target_investment_ratio = max(1 - target_cash_ratio, 0.0)
    current_investment_ratio = sum(adjusted.values())
    gap = target_investment_ratio - current_investment_ratio  # > 0：要加碼；< 0：要減碼

    if gap == 0:
        return adjusted

    if gap > 0:
        adjusted, _ = fill_pool_largest_first(adjusted, list(adjusted), gap)
        return adjusted

    remaining = -gap
    for code in sorted(adjusted, key=lambda c: adjusted[c], reverse=True):
        if remaining <= 0:
            break
        trim = min(adjusted[code], remaining)
        adjusted[code] -= trim
        remaining -= trim
    return adjusted


def apply_active_share_feedback(allocation: dict, active_share_adjustment: dict) -> dict:
    """Active Share 違規時的精確反饋（2026-09-25 補上）：優先降低跟最差ETF
    重疊最深的持股權重，不是整個排除。

    見 agents/compliance_checker.py 的 check_active_share()：overlap_codes
    已經是「投組前10大裡，跟worst_etf權重也高的那幾檔」，依重疊程度排序過，
    這裡只要照比例砍就好，不用重新判斷該砍誰。降低而非歸零，是刻意跟
    stock_selection 階段那種「整檔踢除」的粗略預防措施做出區隔——Compliance
    這裡已經有配完權重的真實數字，可以做更精準的局部調整，不用犧牲整個部位。
    """

    adjusted = dict(allocation)
    for code in active_share_adjustment.get("overlap_codes", []):
        if code in adjusted:
            adjusted[code] = adjusted[code] * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)
    return adjusted


def apply_single_stock_overage_feedback(allocation: dict, overage_adjustment: dict) -> dict:
    """單股超限（加碼造成、或5天寬限期滿到期）的反饋（2026-09-25補上）：把違規股票的
    目標權重砍到上限的 SINGLE_STOCK_OVERAGE_TARGET_RATIO（留安全邊際，不是貼著上限）。

    這個調整改的是「明天的目標權重」，改不了「今天已經持有的部位」——今天的違規已經
    發生，沒辦法透過調整目標權重讓它消失，這個反饋是為了讓明天的部位往合規方向收斂，
    不是要在同一天的重試迴圈裡把今天的檢查變成PASS（那件事本來就做不到，見
    agents/compliance_checker.py 的 check_single_stock_overage() 模組說明）。
    """

    adjusted = dict(allocation)
    for code in overage_adjustment.get("violating_codes", []):
        if code not in adjusted:
            continue
        adjusted[code] = min(adjusted[code], limit_for(code) * settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO)
    return adjusted


def _apply_stock_count_feedback(
    allocation: dict, stock_count_adjustment: dict, state: PipelineState, trace: AllocationTrace
) -> tuple[dict, list[str]]:
    """Risk、Compliance 要求調整檔數時共用：依規則挑要加減的股票。回傳 (配置, 加進來的股票)。"""

    list_decision = decide_stock_list_by_rules(
        stock_count_adjustment, allocation, state["candidate_pool"], state["market_data"]
    )
    allocation = apply_stock_list_changes(allocation, list_decision["stocks_to_add"], list_decision["stocks_to_remove"])
    trace.record("stock_count", allocation)
    return allocation, list_decision["stocks_to_add"]


def _apply_risk_round(allocation: dict, state: PipelineState, trace: AllocationTrace) -> tuple[dict, set[str]]:
    """Risk Checker 的反饋：個股建議權重 → 檔數 → 現金。"""

    suggested_adjustments = state["risk_assessment"].get("suggested_adjustments", {})
    allocation = apply_risk_feedback(allocation, suggested_adjustments)
    trace.record("risk_feedback", allocation)
    added_codes: set[str] = set()
    stock_count_adjustment = suggested_adjustments.get("stock_count_adjustment")
    if stock_count_adjustment:
        allocation, stocks_to_add = _apply_stock_count_feedback(allocation, stock_count_adjustment, state, trace)
        added_codes.update(stocks_to_add)
    cash_adjustment = suggested_adjustments.get("cash")
    if cash_adjustment:
        # Risk 的現金建議放在 "suggested"，apply_cash_feedback 讀的是 "target"
        allocation = apply_cash_feedback(allocation, {"target": cash_adjustment["suggested"]})
        trace.record("cash", allocation)
    return allocation, added_codes


def _apply_compliance_round(allocation: dict, state: PipelineState, trace: AllocationTrace) -> tuple[dict, set[str]]:
    """Compliance 的反饋，順序有意義：
    1. 先移除候選池外的股票，檔數才用移除後的真實數字。
    2. Active Share、單股超限的降權排在現金之前，釋出的錢同一輪就由現金反饋分掉。
    """

    feedback = state["compliance_check"].get("feedback_to_allocator", {})
    added_codes: set[str] = set()
    if feedback.get("stock_range_adjustment"):
        allocation = apply_stock_list_changes(allocation, [], feedback["stock_range_adjustment"]["out_of_range_codes"])
        trace.record("stock_range", allocation)
    if feedback.get("stock_count_adjustment"):
        allocation, stocks_to_add = _apply_stock_count_feedback(allocation, feedback["stock_count_adjustment"], state, trace)
        added_codes.update(stocks_to_add)
    if feedback.get("active_share_adjustment"):
        allocation = apply_active_share_feedback(allocation, feedback["active_share_adjustment"])
        trace.record("active_share", allocation)
    if feedback.get("single_stock_overage_adjustment"):
        allocation = apply_single_stock_overage_feedback(allocation, feedback["single_stock_overage_adjustment"])
        trace.record("single_stock_overage", allocation)
    if feedback.get("cash_adjustment"):
        allocation = apply_cash_feedback(allocation, feedback["cash_adjustment"])
        trace.record("cash", allocation)
    return allocation, added_codes


def apply_pending_feedback(allocation: dict, state: PipelineState, trace: AllocationTrace) -> tuple[dict, set[str]]:
    """依 pending_feedback_source 套用 Risk 或 Compliance 的反饋。

    Returns:
        (調整後的配置, 補檔數加進來的股票——HOLD 閘門不砍，否則檔數又補不回來)
    """

    feedback_source = state.get("pending_feedback_source")
    if feedback_source == "risk":
        return _apply_risk_round(allocation, state, trace)
    if feedback_source == "compliance":
        return _apply_compliance_round(allocation, state, trace)
    return allocation, set()
