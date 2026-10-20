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


MAX_DAILY_ALLOCATION_SHIFT_PCT = 0.05  # 非SELL訊號股票，單日配置變動上限（見apply_daily_allocation_shift_cap說明）


def load_layer2_scores() -> dict[str, float]:
    """讀 stock_selection 算好的 Layer2 score_pct（0-100），當 Allocator 配置權重
    的資料源，取代舊版跟 Layer1-3 候選股大半不重疊的 historical_return.json。

    找不到檔案（理論上不該發生，代表 stock_selection 還沒跑過）回傳空 dict，
    讓 calculate_base_allocation() 走它既有的「全部查無資料時均分」保底邏輯，
    不讓 Allocator 直接崩潰。
    """

    if not settings.LAYER2_CANDIDATES_PATH.exists():
        return {}
    # encoding="utf-8-sig"：這份CSV開頭有UTF-8 BOM，見 stock_selection/run_layer3.py 的說明。
    with open(settings.LAYER2_CANDIDATES_PATH, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {row["code"]: float(row["score_pct"]) for row in rows}


def calculate_layer2_score_weight(code: str, layer2_scores: dict) -> float:
    """權重 = Layer2 score_pct 換算成 0-1 小數。查不到資料的股票（多半是已經
    跌出候選池的孤兒持股，不是本次候選股）保守給 0 分，不給配置——維持「缺
    資料就不給正面待遇」的一貫原則，只是資料源從 historical_return 換成
    Layer2 score_pct。
    """

    return layer2_scores.get(code, 0.0) / 100.0


def calculate_base_allocation(weights: dict, selected_stocks: list[str]) -> dict[str, float]:
    """基礎配置 = 可信度加權報酬率占比 x 80%（方案A，allocator.txt 步驟 1）。

    某股票沒有數值、或數值是負的，視為 0（負報酬不該拿到正配置）。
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
    """信心度調整 = 基礎配置 x (該支信心度 / 平均信心度)（步驟 2）。"""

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
    """特殊處理（步驟 8）：SELL 訊號依 sell_amount 減碼。

    不管是硬停損、超買賣出還是趨勢反轉，「賣 X%」的原意都是賣掉「目前持股」的
    X%，所以一律用目前實際持股價值占帳戶淨值的比例當基準，乘以 (1 - sell_amount)。
    不能用剛從夏普值算出來的目標配置當基準 —— 那代表「理論上應該持有多少」，
    跟「現在持有多少」是兩回事，混用會讓賣出股數對不上規則講的百分比。
    孤兒持股（已經不在今天選股名單、根本沒有夏普配置目標）尤其會算錯。
    """

    adjusted = dict(allocation)
    for code in snapshot.codes_with(SELL):
        sell_amount = snapshot.signal_analysis[code]["position_action"]["sell_amount"]
        adjusted[code] = snapshot.current_weight(code) * (1 - sell_amount)
    return adjusted


def apply_freed_cash_to_buy_signals(
    pre_signal_allocation: dict, post_signal_allocation: dict, snapshot: PortfolioSnapshot
) -> dict:
    """把 apply_signal_adjustment() 因為SELL訊號減碼釋出的資金，第一輪就分配掉，
    不要每天都丟給 Compliance 的現金反饋收拾（2026-09-26 補上）。

    釋出多少錢 = SELL訊號那幾檔，覆蓋前（照分數/信心度算出來的理論配置）跟
    覆蓋後（照sell_amount減碼後的配置）的差額加總。分配順序：
    1. 優先給BUY訊號的股票（今天有新的進場理由，照配置%高低搶額度，頂到上限換下一檔）
    2. BUY都頂到上限還分不完，才給HOLD訊號、且目前真的有持股的股票（維持既有部位
       加碼；剛被SELL訊號減碼的股票故意不在這個名單裡——被動減碼的錢不該又繞回同
       一檔，那樣等於白減碼）
    3. 還分不完，就留著當現金，不勉強塞——這是合理的安全緩衝，不是bug。

    Args:
        pre_signal_allocation: apply_signal_adjustment() 執行「之前」的配置（步驟7的結果）。
        post_signal_allocation: apply_signal_adjustment() 執行「之後」的配置（SELL已覆蓋）。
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
    """非SELL訊號的股票，今天目標配置跟昨天實際配置的差距，限制在
    MAX_DAILY_ALLOCATION_SHIFT_PCT以內（2026-10-06新增，見對話中用軌道A
    真實資料量化出的問題）。

    根因：Allocator每天都是從Layer2分數+今天的信心度/訊號重新算一次配置，
    完全不記得昨天的實際配置是多少——單純因為某檔股票的BUY/HOLD訊號翻轉
    （不是基本面改變，只是K值剛好跨過一個百分位門檻），或其他股票的分數
    變化稀釋/墊高了它在總分池裡的相對權重，當天配置就可能一次性跳動十幾
    個百分點。實測台積電單日從15%摔到3.8%，逼出一筆44,000股、113萬元的
    賣單，手續費燒掉50萬元，投資論點本身完全沒變。

    SELL訊號（硬停損/超買/趨勢反轉）故意排除在這個上限之外——那些是
    Strategist刻意算出來的風險控制決策，sell_amount已經是正確的目標，
    不該被這個防雜訊機制拖慢執行。半導體risk-off的風控調整也在這個函式
    執行之後才套用（見AllocatorAgent.run()的呼叫順序），同樣不受這個
    上限限制。

    「昨天實際配置」＝目前持股股數 x 前一日收盤價 ÷ 帳戶淨值，跟
    apply_signal_adjustment()算current_allocation_pct用的是同一個基準，
    維持全檔一致的時間點語意。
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

    HOLD 的意思是「觀望」：沒持股就是不開新倉（目標 0），有持股就是不加碼（可以
    減碼，例如配置上限、Active Share 要求降權）。Allocator 原本只看 SELL，HOLD
    跟 BUY 一樣照分數配置——10/14 的 2303 停損隔天 Strategist 判「不符合開倉條件」，
    Allocator 還是照分數買回 98 張。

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

    2026-10-17 用 9/22–10/16 練習期回放比較四組（使用者 10/18 選定依比例）：
    | 組別 | HOLD卻買進 | 來回交易 | 成本 | 合規沒過 | 現金最高 |
    | 現況（照分數配置） | 22 | 32 | 661萬 | 0 | 23.2% |
    | 空出來留現金 | 0 | 16 | 663萬 | 6天 | 35.1%（超過官方25%） |
    | 由大到小塞給BUY | 0 | 19 | 878萬 | 0 | 21.9% |
    | 依比例分給BUY（採用） | 0 | 21 | 913萬 | 0 | 19.7% |
    依比例比由大到小多 35 萬成本，換來分散在多檔、現金離 25% 上限較遠。

    AllocatorAgent.run() 呼叫兩次：反饋調整之前一次（補檔數、現金反饋才看得到真實配置），
    單股上限之前再一次（攔住現金反饋加回 HOLD 的錢），不用在每個調整步驟各自判斷信號。

    轉給 BUY 的錢最多補到 settings.TARGET_INVESTMENT_RATIO，其餘留現金。

    ineligible_buy_codes：不收空出來資金的 BUY 股票（半導體防禦期間的半導體股，
    不能把防禦模式減掉的錢又塞回去）。
    """

    adjusted, surplus = cap_hold_signals_at_current(allocation, snapshot, exempt_codes)
    if surplus <= 0:
        return adjusted

    # 轉給 BUY 最多補到目標投資比例，不能把現金壓到安全水位以下——回放實測沒有這條
    # 上限時，10/02 現金只剩 0.2%、10/05 現金變負數，整組觸發 100% 現金保底。
    room_to_investment_target = max(settings.TARGET_INVESTMENT_RATIO - sum(adjusted.values()), 0.0)
    surplus = min(surplus, room_to_investment_target)

    buy_codes = [code for code in snapshot.codes_with(BUY) if code in adjusted and code not in ineligible_buy_codes]
    rooms = {code: _buy_signal_room(code, adjusted, snapshot) for code in buy_codes}
    return fill_rooms_pro_rata(adjusted, rooms, surplus)


def apply_buy_signal_floor(allocation: dict, snapshot: PortfolioSnapshot) -> dict:
    """BUY 鎖（#27）：BUY 信號的持股，目標配置不低於目前實際持股權重。

    跟 HOLD 閘門（cap_hold_signals_at_current）對稱：HOLD 不准加碼，BUY 不准減碼。
    9/22–10/16 回放：Allocator 每天從零重算，信心度 0.9↔0.65 跳動、分數稀釋就減碼 BUY，
    幾天後又買回；33 筆調配置賣出沒有一筆是官方規則逼的。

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
    """半導體risk-off防禦模式觸發時的配置調整（見
    utils/macro_risk_signals.py、agents/selector.py 的模組說明）：

    1. 半導體持股的配置打 SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER 折扣。
    2. 釋出的資金裡，先保底撥 TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT 給電信
       三雄（settings.TELECOM_DEFENSIVE_WHITELIST，均分；只處理Selector
       已經換進selected_stocks的那幾檔，不在allocation裡的不處理）。
    3. 剩下的部分按比例灌回其他非半導體、非電信三雄的持股——跟
       research/semiconductor_risk_off_rebalance_backtest.py 校準
       時用的調整公式一致，數字(0.5、5%)是從那份回測抓出來的保守初始值，
       不是網格搜尋裡表現最好的邊緣值（同一份歷史資料拿來驗證訊號存在、
       又拿來校準參數，magnitude本身就會比實際上線樂觀，保守值是刻意的
       選擇）。

    電信三雄即使保底，也不會超過半導體釋出的資金量——TELECOM_DEFENSIVE_
    MINIMUM_WEIGHT_PCT(5%)遠小於典型半導體曝險打五折釋出的量，正常情況
    不會發生「保底金額超過釋出金額」這種要另外防呆的邊界，維持跟回測
    腳本一樣的簡單實作。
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
    """檢查上限（步驟 3）：2330 <= 25%，其他 <= 10%。"""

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
