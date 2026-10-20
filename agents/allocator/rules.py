"""
信號驅動的配置規則：Layer2 分數 → 信心度 → SELL 減碼 → 釋出資金 → 單日上限 → BUY 鎖，
以及 HOLD 閘門、半導體防禦、單股上限裁切。

不做什麼：不處理 Risk／Compliance 反饋（feedback.py），不換算股數（orders.py）。
上游：AllocatorAgent.run()。
不變量：SELL 一律以目前持股為基準減碼；HOLD 不加碼；投資比例不超過 TARGET_INVESTMENT_RATIO。
"""

import csv

from config import settings
from agents.allocator.distribution import fill_pool_largest_first, fill_pool_pro_rata, fill_rooms_pro_rata
from agents.allocator.snapshot import BUY, HOLD, SELL, PortfolioSnapshot
from agents.allocator.trace import AllocationTrace
from utils.single_stock_overage import limit_for


MAX_DAILY_ALLOCATION_SHIFT_PCT = 0.05  # 非 SELL 股票單日配置變動上限（見 apply_daily_allocation_shift_cap）


def load_layer2_scores() -> dict[str, float]:
    """讀 stock_selection 算好的 Layer2 score_pct（0-100），當基礎配置的權重來源。

    進 Selector 候選名單的股票一定有 Layer2 分數（ADR-0002）。找不到檔案代表選股還沒跑過，
    回傳空 dict，讓 calculate_base_allocation() 退回均分。
    """

    if not settings.LAYER2_CANDIDATES_PATH.exists():
        return {}
    # encoding="utf-8-sig"：這份CSV開頭有UTF-8 BOM，見 stock_selection/run_layer3.py 的說明。
    with open(settings.LAYER2_CANDIDATES_PATH, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {row["code"]: float(row["score_pct"]) for row in rows}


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


def apply_signal_adjustment(allocation: dict, snapshot: PortfolioSnapshot) -> dict:
    """SELL 信號依 sell_amount 減碼：目標 = 目前持股權重 × (1 − sell_amount)。

    硬停損、超買、趨勢反轉的「賣 X%」都是賣掉目前持股的 X%，所以基準是目前持股，
    不是剛算出來的目標配置；孤兒持股沒有目標配置，用目標當基準會算錯。
    """

    adjusted = dict(allocation)
    for code in snapshot.codes_with(SELL):
        sell_amount = snapshot.signal_analysis[code]["position_action"]["sell_amount"]
        adjusted[code] = snapshot.current_weight(code) * (1 - sell_amount)
    return adjusted


def apply_freed_cash_to_buy_signals(
    pre_signal_allocation: dict, post_signal_allocation: dict, snapshot: PortfolioSnapshot
) -> dict:
    """SELL 減碼釋出的資金在第一輪就分掉，否則現金每天超標、要靠 Compliance 重試補回。

    釋出資金 = SELL 股票減碼前後的配置差額合計。分配順序：
    1. BUY 信號的股票（今天有進場理由）。
    2. 分不完，再給有持股的 HOLD 股票；SELL 股票本身不收，否則等於白減碼。
    3. 還分不完就留現金。
    分法由 settings.FREED_CASH_PRO_RATA_ENABLED 決定：依比例，或由大到小塞滿。

    Args:
        pre_signal_allocation: SELL 減碼之前的配置。
        post_signal_allocation: SELL 減碼之後的配置。
    """

    freed_pct = sum(
        max(pre_signal_allocation.get(code, 0.0) - post_signal_allocation.get(code, 0.0), 0.0)
        for code in snapshot.codes_with(SELL)
    )
    if freed_pct <= 0:
        return dict(post_signal_allocation)

    fill_pool = fill_pool_pro_rata if settings.FREED_CASH_PRO_RATA_ENABLED else fill_pool_largest_first
    adjusted, remaining = fill_pool(post_signal_allocation, snapshot.codes_with(BUY), freed_pct)

    if remaining > 0:
        held_hold_codes = [code for code in snapshot.codes_with(HOLD) if snapshot.shares_of(code) > 0]
        adjusted, remaining = fill_pool(adjusted, held_hold_codes, remaining)

    return adjusted


def apply_daily_allocation_shift_cap(allocation: dict, snapshot: PortfolioSnapshot) -> dict:
    """非 SELL 股票的目標配置，與目前持股權重的差距限制在 MAX_DAILY_ALLOCATION_SHIFT_PCT 內。

    Allocator 每天從分數重算，不記得昨天的配置；信號翻轉或其他股票分數變化，
    就可能讓一檔配置單日跳十幾個百分點（台積電曾 15%→3.8%，手續費 50 萬）。
    SELL 是 Strategist 的風控決定、半導體防禦在這步之後才套用，兩者都不受此上限。
    """

    adjusted = dict(allocation)
    for code, target in allocation.items():
        if snapshot.action_of(code) == SELL:
            continue
        yesterday_allocation = snapshot.current_weight(code)
        lower_bound = max(yesterday_allocation - MAX_DAILY_ALLOCATION_SHIFT_PCT, 0.0)
        upper_bound = yesterday_allocation + MAX_DAILY_ALLOCATION_SHIFT_PCT
        adjusted[code] = min(max(target, lower_bound), upper_bound)

    return adjusted


def cap_hold_signals_at_current(
    allocation: dict, snapshot: PortfolioSnapshot, exempt_codes: set[str]
) -> tuple[dict, float]:
    """HOLD 信號的股票，目標配置不得高於目前實際持股權重（#6）。

    HOLD 是「觀望」：沒持股就不開新倉（目標 0），有持股就不加碼（可以減碼，
    例如配置上限、Active Share 要求降權）。

    exempt_codes：合規要求補足檔數時加進來的股票，那是為了符合官方檔數規則，
    不是信號決定，砍掉會讓檔數補不回來、合規重試空轉。

    Returns:
        (調整後的配置, 被砍掉的配置合計＝空出來要重新分配的資金%)
    """

    adjusted = dict(allocation)
    surplus = 0.0
    for code, target in allocation.items():
        if code in exempt_codes or snapshot.action_of(code) != HOLD:
            continue
        current_pct = snapshot.current_weight(code)
        if target > current_pct:
            adjusted[code] = current_pct
            surplus += target - current_pct
    return adjusted, surplus


def _buy_signal_room(code: str, allocation: dict, snapshot: PortfolioSnapshot) -> float:
    """BUY 股票還能加碼多少%：同時受單股上限、單日變動上限（MAX_DAILY_ALLOCATION_SHIFT_PCT）限制。"""

    ceiling = min(limit_for(code), snapshot.current_weight(code) + MAX_DAILY_ALLOCATION_SHIFT_PCT)
    return max(ceiling - allocation.get(code, 0.0), 0.0)


def apply_hold_signal_gate(
    allocation: dict, snapshot: PortfolioSnapshot, exempt_codes: set[str], ineligible_buy_codes: set[str]
) -> dict:
    """HOLD 不准加碼，空出來的錢依配置比例分給 BUY 信號的股票（#6）。

    不留現金（現金會超過官方 25% 上限），也不由大到小塞（錢集中在少數幾檔）；#6 回放，使用者 10/18 選定。
    轉給 BUY 的錢最多補到 settings.TARGET_INVESTMENT_RATIO，其餘留現金。
    AllocatorAgent.run() 在反饋前後各呼叫一次，不用在每個調整步驟各自判斷信號。

    ineligible_buy_codes：不收空出來資金的 BUY 股票（半導體防禦期間的半導體股，
    不能把防禦模式減掉的錢又塞回去）。
    """

    adjusted, surplus = cap_hold_signals_at_current(allocation, snapshot, exempt_codes)
    if surplus <= 0:
        return adjusted

    # 不補到目標投資比例以上，否則現金會被壓到負數、觸發 100% 現金保底（#6）
    room_to_investment_target = max(settings.TARGET_INVESTMENT_RATIO - sum(adjusted.values()), 0.0)
    surplus = min(surplus, room_to_investment_target)

    buy_codes = [code for code in snapshot.codes_with(BUY) if code in adjusted and code not in ineligible_buy_codes]
    rooms = {code: _buy_signal_room(code, adjusted, snapshot) for code in buy_codes}
    return fill_rooms_pro_rata(adjusted, rooms, surplus)


def apply_buy_signal_floor(allocation: dict, snapshot: PortfolioSnapshot) -> dict:
    """BUY 鎖（#27）：BUY 信號的持股，目標配置不低於目前實際持股權重。

    跟 HOLD 閘門對稱：HOLD 不准加碼，BUY 不准減碼。Allocator 每天從零重算，
    信心度跳動或分數稀釋就會減碼 BUY、幾天後又買回。

    鎖讓路給三件事：
    1. 單股上限：底線最多到上限，超過的照樣減碼。
    2. 投資比例：底線墊高的錢，先從沒被鎖的配置（新倉、加碼、HOLD）依比例扣；
       不夠扣才等比例壓低底線，總投資不超過 max(原本合計, TARGET_INVESTMENT_RATIO)，現金不會被吃光。
    3. 之後的風控／合規反饋與半導體防禦：在這一步之後執行，照樣可以減碼。
    """

    floors = {}
    for code, target in allocation.items():
        if snapshot.action_of(code) != BUY:
            continue
        current_pct = snapshot.current_weight(code)
        floor_pct = min(current_pct, limit_for(code))
        if floor_pct > target:
            floors[code] = floor_pct
    if not floors:
        return dict(allocation)

    investment_budget = max(sum(allocation.values()), settings.TARGET_INVESTMENT_RATIO)
    total_floor = sum(floors.values())
    if total_floor >= investment_budget:
        # 底線本身就超過預算：只留鎖住的股票，等比例壓到預算內
        scale_factor = investment_budget / total_floor
        return {code: floors.get(code, 0.0) * scale_factor for code in allocation}

    # 沒被鎖的配置＝除了底線之外的部分，依比例縮到「預算 − 底線合計」
    unlocked = {code: target for code, target in allocation.items() if code not in floors}
    unlocked_total = sum(unlocked.values())
    unlocked_budget = investment_budget - total_floor
    unlocked_scale = min(unlocked_budget / unlocked_total, 1.0) if unlocked_total > 0 else 1.0
    adjusted = {code: target * unlocked_scale for code, target in unlocked.items()}
    adjusted.update(floors)
    return adjusted


def apply_semiconductor_risk_off_adjustment(allocation: dict, sector_by_code: dict) -> dict:
    """半導體防禦模式的配置調整（訊號見 utils/macro_risk_signals.py）：

    1. 半導體持股配置乘上 SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER。
    2. 釋出的資金先撥 TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT 均分給已在配置裡的電信三雄。
    3. 剩下的依比例加回其他非半導體、非電信股。
    公式與參數來自 research/semiconductor_risk_off_rebalance_backtest.py 的保守值。
    電信保底（5%）遠小於半導體打折釋出的量，所以不另外處理保底超過釋出的情況。
    """

    semiconductor_codes = [c for c in allocation if sector_by_code.get(c) == settings.SEMICONDUCTOR_SECTOR_NAME]
    telecom_codes_present = [c for c in settings.TELECOM_DEFENSIVE_WHITELIST if c in allocation]
    non_semi_non_telecom_codes = [
        c for c in allocation if c not in semiconductor_codes and c not in telecom_codes_present
    ]

    adjusted = dict(allocation)
    freed = sum(allocation[c] - allocation[c] * settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER for c in semiconductor_codes)
    for code in semiconductor_codes:
        adjusted[code] = allocation[code] * settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER

    telecom_floor_total = 0.0
    if telecom_codes_present:
        floor_each = settings.TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT / len(telecom_codes_present)
        for code in telecom_codes_present:
            adjusted[code] = floor_each
        telecom_floor_total = floor_each * len(telecom_codes_present)

    remaining_freed = freed - telecom_floor_total
    non_semi_total = sum(adjusted[c] for c in non_semi_non_telecom_codes)
    if non_semi_total > 0 and remaining_freed != 0:
        scale_factor = (non_semi_total + remaining_freed) / non_semi_total
        for code in non_semi_non_telecom_codes:
            adjusted[code] *= scale_factor

    return adjusted


def enforce_allocation_caps(allocation: dict) -> dict:
    """單股上限裁切：台積電 ≤25%，其他 ≤10%（limit_for）。"""

    return {code: min(value, limit_for(code)) for code, value in allocation.items()}


def build_signal_allocation(snapshot: PortfolioSnapshot, layer2_scores: dict, trace: AllocationTrace) -> dict:
    """信號驅動的目標配置：Layer2 分數 → 信心度 → SELL 減碼 → 釋出資金 → 單日上限 → BUY 鎖。

    單日上限排在 SELL 減碼之後：SELL 是 Strategist 的風控決定，不受防雜訊上限拖慢。
    """

    selected_stocks = list(snapshot.signal_analysis)
    confidences = {code: signal["confidence"] for code, signal in snapshot.signal_analysis.items()}
    score_weights = {code: calculate_layer2_score_weight(code, layer2_scores) for code in selected_stocks}
    allocation = calculate_base_allocation(score_weights, selected_stocks)
    trace.record("selection_score", allocation)
    allocation = apply_confidence_adjustment(allocation, confidences)
    trace.record("confidence", allocation)
    pre_signal_allocation = allocation
    allocation = apply_signal_adjustment(allocation, snapshot)
    trace.record("signal", allocation)
    allocation = apply_freed_cash_to_buy_signals(pre_signal_allocation, allocation, snapshot)
    trace.record("freed_cash", allocation)
    allocation = apply_daily_allocation_shift_cap(allocation, snapshot)
    trace.record("shift_cap", allocation)
    if settings.ALLOCATOR_BUY_LOCK_ENABLED:
        allocation = apply_buy_signal_floor(allocation, snapshot)
        trace.record("buy_lock", allocation)
    return allocation
