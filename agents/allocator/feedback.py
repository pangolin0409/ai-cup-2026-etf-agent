"""
Risk Checker、Compliance Checker 退回時的配置調整：個股權重、檔數、現金、Active Share、單股超限。

不做什麼：不判斷是否違規，只照上游給的 feedback 調整。
上游：state 的 pending_feedback_source、risk_assessment、compliance_check；
補檔數另讀 selected_stocks、bench_stocks、signal_analysis（先補上游審過的股票）。
下游：回傳補檔數加進來的股票，HOLD 閘門不砍。
"""

from config import settings
from agents.allocator.distribution import fill_pool_largest_first
from agents.allocator.rules import semiconductor_codes_ineligible_for_buy
from agents.allocator.snapshot import BUY, HOLD
from agents.allocator.trace import AllocationTrace
from agents.selector import calculate_selection_score, is_excluded_by_avoidance_rules
from utils.rules.single_stock_overage import limit_for
from utils.runtime.state_manager import PipelineState


STOCK_LIST_STARTER_ALLOCATION = settings.OTHER_STOCK_ALLOCATION_LIMIT * 0.3  # 新加入股票的起始配置，避免一次拉高風險
SECTOR_CONCENTRATION_PENALTY_WEIGHT = 100  # 產業占比每 1% 換算成的得分扣分，數字越大越鼓勵分散


def apply_risk_feedback(allocation: dict, suggested_adjustments: dict) -> dict:
    """Risk Checker 建議的個股權重，直接覆寫配置；現金與檔數另外處理。"""

    adjusted = dict(allocation)
    for code, adjustment in suggested_adjustments.items():
        if code in ("cash", "stock_count_adjustment"):
            continue  # 現金另外在 apply_cash_feedback 處理，檔數另外在 decide_stock_list_by_rules 處理
        if code in adjusted:
            adjusted[code] = adjustment["suggested"]
    return adjusted


def apply_stock_list_changes(allocation: dict, stocks_to_add: list[str], stocks_to_remove: list[str]) -> dict:
    """把「要加入/移除哪些股票」的決定套用到配置上：加入給起始配置、移除配置歸零。

    移除設成 0.0 而不是刪掉 key：刪掉的話 build_allocation_plan() 不會算這檔，
    有持股就永遠產生不了賣出委託。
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
    """還沒被選中、可以考慮加入的候選股，附上技術面分數（重用 Selector 的計分公式）。

    一樣要過 Selector 的當日安全閥：今天超買或重挫的股票，Selector 擋掉了，這裡也不能補回來。
    """

    candidates = {}
    for candidate in candidate_pool:
        code = candidate["code"]
        if code in already_selected:
            continue
        indicators = market_data.get(code)
        if not indicators or is_excluded_by_avoidance_rules(indicators)[0]:
            continue
        score = calculate_selection_score(
            indicators["MA20"], indicators["MA60"], indicators["K"], indicators["D"]
        )
        candidates[code] = {"sector": candidate.get("sector", "未分類"), "score": score}
    return candidates


def rank_reviewed_fill_codes(state: PipelineState) -> list[str]:
    """補檔數優先挑上游審過的股票：Selector 選進來（主名單或候補）且 Strategist 給 BUY／HOLD。

    排序：BUY 先於 HOLD（使用者 2026-10-21 選定：候補的 BUY 優先於主名單的 HOLD），
    同信號比信心度，再比主名單先於候補。
    """

    signals = state.get("signal_analysis", {})
    origin = {code: 0 for code in state.get("selected_stocks", [])}
    origin.update({code: 1 for code in state.get("bench_stocks", []) if code not in origin})
    reviewed = [code for code in origin if signals.get(code, {}).get("action") in (BUY, HOLD)]
    return sorted(
        reviewed,
        key=lambda code: (signals[code]["action"] != BUY, -signals[code].get("confidence", 0.0), origin[code]),
    )


def decide_stock_list_by_rules(
    stock_count_adjustment: dict,
    allocation: dict,
    candidate_pool: list[dict],
    market_data: dict,
    reviewed_codes: list[str] = (),
    ineligible_codes: set[str] = frozenset(),
    already_reviewed: set[str] = frozenset(),
) -> dict:
    """檔數超過上限時，移除配置最低、產業占比偏高的股票；不足時先照順序補 reviewed_codes，
    還不夠才從候選池依技術面分數扣產業集中度挑。

    ineligible_codes：兩邊都不能補的股票（半導體防禦期間的半導體股）。
    already_reviewed：Strategist 分析過的股票，候選池那一輪不再考慮（含 SELL，不能從候選池繞回來）。
    """

    stock_sectors = {c["code"]: c.get("sector", "未分類") for c in candidate_pool}
    # 檔數只算配置 > 0 的股票，跟 Compliance check_stock_count() 算 target_shares > 0 一致（#6）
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
    stocks_to_add = [
        code for code in reviewed_codes if code not in already_selected and code not in ineligible_codes
    ][:shortage]
    if len(stocks_to_add) == shortage:
        return {"stocks_to_add": stocks_to_add, "stocks_to_remove": []}

    unavailable = already_selected | set(ineligible_codes) | set(already_reviewed) | set(reviewed_codes)
    addable_candidates = _describe_addable_candidates(candidate_pool, unavailable, market_data)
    sector_totals = _compute_sector_totals(allocation, stock_sectors)

    def diversification_adjusted_score(code: str) -> float:
        sector = addable_candidates[code]["sector"]
        # 該產業目前占比越高，分數扣越多，鼓勵補進還沒過重的產業
        sector_penalty = sector_totals.get(sector, 0.0) * SECTOR_CONCENTRATION_PENALTY_WEIGHT
        return addable_candidates[code]["score"] - sector_penalty

    ranked_candidates = sorted(addable_candidates, key=diversification_adjusted_score, reverse=True)
    stocks_to_add += ranked_candidates[: shortage - len(stocks_to_add)]
    return {"stocks_to_add": stocks_to_add, "stocks_to_remove": []}


def apply_cash_feedback(allocation: dict, cash_adjustment: dict) -> dict:
    """把投資比例調到 1 − 目標現金比例，兩個方向都先動占比最高的部位，不齊頭式調整。

    現金不足：從占比最高的股票依序減碼。
    現金太多：從占比最高的股票依序加碼，每檔頂到單股上限為止。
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
    """Active Share 違規：跟最差 ETF 重疊的持股降權 ACTIVE_SHARE_TRIM_RATIO，不整檔排除。

    overlap_codes 由 compliance_checker.check_active_share() 挑好；這裡已有配完的權重，
    可以局部降權，不必像選股階段那樣整檔踢除。
    """

    adjusted = dict(allocation)
    for code in active_share_adjustment.get("overlap_codes", []):
        if code in adjusted:
            adjusted[code] = adjusted[code] * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)
    return adjusted


def apply_single_stock_overage_feedback(allocation: dict, overage_adjustment: dict) -> dict:
    """單股超限：違規股票的目標權重壓到上限 × SINGLE_STOCK_OVERAGE_TARGET_RATIO，留安全邊際。

    改的是之後的目標權重，改不了今天已持有的部位，所以不會讓當天的檢查變成 PASS
    （見 compliance_checker.check_single_stock_overage()）。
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

    signals = state.get("signal_analysis", {})
    reviewed_universe = set(state.get("selected_stocks", [])) | set(state.get("bench_stocks", []))
    list_decision = decide_stock_list_by_rules(
        stock_count_adjustment, allocation, state["candidate_pool"], state["market_data"],
        reviewed_codes=rank_reviewed_fill_codes(state),
        ineligible_codes=semiconductor_codes_ineligible_for_buy(state),
        already_reviewed=reviewed_universe & set(signals),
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
