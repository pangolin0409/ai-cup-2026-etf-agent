"""
Allocator Agent - 計算每支股票的買賣股數，支持反饋調整

100% 確定性 Python，不呼叫 LLM。原因：所有算術（基礎配置、信心度調整、股數
換算、上限裁切）本來就只有唯一正解；連「合規要求調整持股檔數時，該加減哪幾
檔」這個原本考慮過交給 LLM 的判斷，仔細檢查後發現 LLM 能看到的資訊（score、
sector）跟一個排序公式完全一樣，沒有額外判斷依據，而且這個決策點觸發頻率很
低，不值得為了它付出 API 成本/延遲/格式風險。所以整個 Allocator 都跟 Risk
Checker、Compliance Checker 一樣，是確定性、可測試、可重現的規則運算。

方案 A（報酬優先策略，2026-09-20 定案）：基礎配置改用可信度加權歷史報酬率
（historical_return，見 agents.selector.calculate_credibility_weighted_return），
不再用夏普值——比賽用扣完手續費/證交稅的最終 NAV 排名，不是風險調整後報酬，
競賽硬規則已經強制分散，直接以報酬最大化為主。

【2026-09-24 修正】historical_return.json 是舊方案A時代「backtest_100_comparison.csv
前40檔（依Sharpe值）」的6年回測結果，跟 stock_selection 的 Layer1→2→3 新候選股
大半不重疊——實測 20 檔候選裡只有 8 檔查得到資料，其餘 12 檔 calculate_
credibility_weighted_return() 查不到資料回傳 0.0，被 calculate_base_allocation()
分到 0% 配置（不是均分，因為只要有任何一檔正權重，分母 Σ正權重 就 >0），最終
只有 9 檔真的建倉、現金空轉 35%+。基礎配置權重來源改成 stock_selection 已經算好
的 Layer2 score_pct（見 load_layer2_scores() / calculate_layer2_score_weight()）—
—凡是進到 Selector 候選名單的股票，一定是 Layer2 算過分數的，不會再有這種大面
積查不到資料的落差。calculate_base_allocation() 本身的公式與缺資料保底邏輯
（全部查無資料時退回均分）都不用改，只是換了權重輸入來源。

同一批定案也修正了兩個原本沒處理好的地方：
1. 整股交易：calculate_target_shares() 改成以「張」（1000股）為單位無條件捨去，
   不再是任意整數股數（台股現股交易只能整張下單，不能零股）。
2. 交易成本：build_allocation_plan() 會算手續費（買賣雙邊）+ 證交稅（只收賣出），
   從 final_cash 扣除，因為主辦方公告 NAV 是扣完這些之後才計算（見
   settings.BROKERAGE_FEE_RATE / SECURITIES_TRANSACTION_TAX_RATE）。

【2026-09-26 補上 apply_freed_cash_to_buy_signals()】用9/8~9/18真實資料連續跑9天
模擬時發現：除了冷啟動第一天，後面每一天第一輪配置的現金比例都爆到35%~60%，每次
都要靠 Compliance 的現金反饋才修回目標水位。根因追出來：apply_signal_adjustment()
把SELL訊號那幾檔的配置砍下去之後，釋出的資金在第一輪完全沒有被重新分配，直接變成
閒置現金，要等 Compliance FAIL_WITH_FEEDBACK 那一輪才會補回去——不是算錯，是每天
都要多繞一次重試才對，白白多用掉合規重試的容錯額度。修法：SELL釋出的資金第一輪就
依序分給BUY訊號的股票（今天有新進場理由，優先）、分不完再給HOLD訊號且目前真的有
持股的股票（維持既有部位加碼），分不完的才留著當現金——不會分回SELL那檔本身（那樣
等於白減碼）。這是Allocator配置演算法本身的邏輯缺口，跟 Strategist 該不該下這麼多
SELL訊號（策略層級的判斷）是分開的兩件事。
"""

import csv

from config import settings
from agents.base_agent import BaseAgent
from agents.selector import calculate_selection_score
from utils.single_stock_overage import limit_for
from utils.state_manager import PipelineState

BUY, SELL, HOLD = "BUY", "SELL", "HOLD"

STOCK_LIST_STARTER_ALLOCATION = settings.OTHER_STOCK_ALLOCATION_LIMIT * 0.3  # 新加入股票的起始配置，避免一次拉高風險
SECTOR_CONCENTRATION_PENALTY_WEIGHT = 100  # 產業占比每 1% 換算成的得分扣分，數字越大越鼓勵分散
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


def apply_signal_adjustment(
    allocation: dict, signal_analysis: dict, current_holdings: dict, market_data: dict, account_value: float
) -> dict:
    """特殊處理（步驟 8）：SELL 訊號依 sell_amount 減碼。

    不管是硬停損、超買賣出還是趨勢反轉，「賣 X%」的原意都是賣掉「目前持股」的
    X%，所以一律用目前實際持股價值占帳戶淨值的比例當基準，乘以 (1 - sell_amount)。
    不能用剛從夏普值算出來的目標配置當基準 —— 那代表「理論上應該持有多少」，
    跟「現在持有多少」是兩回事，混用會讓賣出股數對不上規則講的百分比。
    孤兒持股（已經不在今天選股名單、根本沒有夏普配置目標）尤其會算錯。
    """

    adjusted = dict(allocation)
    for code, signal in signal_analysis.items():
        if signal.get("action") != SELL:
            continue
        sell_amount = signal["position_action"]["sell_amount"]
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        indicators = market_data.get(code)

        if current_shares and indicators and account_value:
            # account_value 是前一日收盤淨值，要配對「前一日收盤價」才是同一個
            # 時間點的基準；官方成交均價是今天收盤後才會知道的數字，寫 D-Plan
            # 當下（盤前）根本不存在，不能拿來反推「目前持股占淨值多少比例」。
            current_allocation_pct = current_shares * indicators["order_sizing_close"] / account_value
        else:
            current_allocation_pct = 0.0  # 沒有持股或沒有股價資料，代表本來就沒有部位可賣

        adjusted[code] = current_allocation_pct * (1 - sell_amount)
    return adjusted


def _fill_pool_into_codes(allocation: dict, codes: list[str], pool_amount: float) -> tuple[dict, float]:
    """把一筆資金池，依配置%由高到低依序塞給指定的股票清單，頂到上限就換下一檔。

    跟 apply_cash_feedback() 現金太多要加碼那個分支同一套邏輯（見那裡的說明），
    這裡抽出來重用，不用另外發明一套新的分配公式。

    Returns:
        (調整後的allocation, 還剩多少沒塞完的資金池)——剩下的代表這批股票全部
        頂到上限還裝不下，呼叫端可以決定要不要再塞給下一批候選（例如HOLD持倉），
        或乾脆留著當現金。
    """

    adjusted = dict(allocation)
    remaining = pool_amount
    if remaining <= 0 or not codes:
        return adjusted, remaining

    ranking = sorted(codes, key=lambda c: adjusted.get(c, 0.0), reverse=True)
    for code in ranking:
        if remaining <= 0:
            break
        limit = (
            settings.TSMC_ALLOCATION_LIMIT
            if code == settings.TSMC_STOCK_CODE
            else settings.OTHER_STOCK_ALLOCATION_LIMIT
        )
        room = max(limit - adjusted.get(code, 0.0), 0.0)
        add = min(room, remaining)
        adjusted[code] = adjusted.get(code, 0.0) + add
        remaining -= add
    return adjusted, remaining


def _fill_pool_pro_rata(allocation: dict, codes: list[str], pool_amount: float) -> tuple[dict, float]:
    """釋出資金依目前配置比例分給指定股票（#12／#27 ④），頂到單股上限的多出來再分給其他檔。

    跟 _fill_pool_into_codes() 同樣的輸入輸出，只換分法：原本由配置最高的先拿到滿，
    10/13–10/14 2882 權重 3%→7%→4%，錢集中在少數幾檔、隔天又減回去。
    分法跟 HOLD 閘門一致（_fill_pro_rata，使用者 10/18 選定依比例）。
    """

    if pool_amount <= 0 or not codes:
        return dict(allocation), pool_amount
    rooms = {code: max(limit_for(code) - allocation.get(code, 0.0), 0.0) for code in codes}
    adjusted = _fill_pro_rata(allocation, rooms, pool_amount)
    distributed = sum(adjusted.values()) - sum(allocation.values())
    return adjusted, max(pool_amount - distributed, 0.0)


def apply_freed_cash_to_buy_signals(
    pre_signal_allocation: dict, post_signal_allocation: dict, signal_analysis: dict, current_holdings: dict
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

    sell_codes = [code for code, signal in signal_analysis.items() if signal.get("action") == SELL]
    freed_pct = sum(
        max(pre_signal_allocation.get(code, 0.0) - post_signal_allocation.get(code, 0.0), 0.0)
        for code in sell_codes
    )
    if freed_pct <= 0:
        return dict(post_signal_allocation)

    fill_pool = _fill_pool_pro_rata if settings.FREED_CASH_PRO_RATA_ENABLED else _fill_pool_into_codes
    buy_codes = [code for code, signal in signal_analysis.items() if signal.get("action") == BUY]
    adjusted, remaining = fill_pool(post_signal_allocation, buy_codes, freed_pct)

    if remaining > 0:
        hold_codes = [
            code
            for code, signal in signal_analysis.items()
            if signal.get("action") == HOLD and current_holdings.get(code, {}).get("shares", 0) > 0
        ]
        adjusted, remaining = fill_pool(adjusted, hold_codes, remaining)

    return adjusted


def apply_daily_allocation_shift_cap(
    allocation: dict, signal_analysis: dict, current_holdings: dict, market_data: dict, account_value: float
) -> dict:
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
        if signal_analysis.get(code, {}).get("action") == SELL:
            continue

        indicators = market_data.get(code)
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        if current_shares and indicators and account_value:
            yesterday_allocation = current_shares * indicators["order_sizing_close"] / account_value
        else:
            yesterday_allocation = 0.0

        lower_bound = max(yesterday_allocation - MAX_DAILY_ALLOCATION_SHIFT_PCT, 0.0)
        upper_bound = yesterday_allocation + MAX_DAILY_ALLOCATION_SHIFT_PCT
        adjusted[code] = min(max(target, lower_bound), upper_bound)

    return adjusted


MIN_DISTRIBUTABLE_SURPLUS = 1e-9  # 剩下的資金小於此值視為分完，避免浮點雜訊讓迴圈空轉


def _current_allocation_pct(code: str, current_holdings: dict, market_data: dict, account_value: float) -> float:
    """目前實際持股權重 = 持股股數 × 前一日收盤價 ÷ 帳戶淨值（跟 apply_signal_adjustment 同一個基準）。"""

    current_shares = current_holdings.get(code, {}).get("shares", 0)
    indicators = market_data.get(code)
    if not current_shares or not indicators or not account_value:
        return 0.0
    return current_shares * indicators["order_sizing_close"] / account_value


def cap_hold_signals_at_current(
    allocation: dict,
    signal_analysis: dict,
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    exempt_codes: set[str],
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
        if code in exempt_codes or signal_analysis.get(code, {}).get("action") != HOLD:
            continue
        current_pct = _current_allocation_pct(code, current_holdings, market_data, account_value)
        if target > current_pct:
            adjusted[code] = current_pct
            surplus += target - current_pct
    return adjusted, surplus


def _buy_signal_room(
    code: str, allocation: dict, current_holdings: dict, market_data: dict, account_value: float
) -> float:
    """BUY 股票還能加碼多少%：同時受單股上限、單日變動上限（MAX_DAILY_ALLOCATION_SHIFT_PCT）限制。"""

    single_stock_limit = (
        settings.TSMC_ALLOCATION_LIMIT if code == settings.TSMC_STOCK_CODE else settings.OTHER_STOCK_ALLOCATION_LIMIT
    )
    yesterday_pct = _current_allocation_pct(code, current_holdings, market_data, account_value)
    ceiling = min(single_stock_limit, yesterday_pct + MAX_DAILY_ALLOCATION_SHIFT_PCT)
    return max(ceiling - allocation.get(code, 0.0), 0.0)


def _fill_pro_rata(allocation: dict, rooms: dict[str, float], surplus: float) -> dict:
    """依目前配置比例分攤；某檔頂到加碼空間，多的再依比例分給其他還有空間的股票（注水法）。"""

    adjusted = dict(allocation)
    remaining_rooms = dict(rooms)
    remaining = surplus
    while remaining > MIN_DISTRIBUTABLE_SURPLUS:
        open_codes = [code for code, room in remaining_rooms.items() if room > MIN_DISTRIBUTABLE_SURPLUS]
        if not open_codes:
            break
        weight_by_code = {code: adjusted.get(code, 0.0) for code in open_codes}
        total_weight = sum(weight_by_code.values())
        if total_weight <= 0:
            weight_by_code = {code: 1.0 for code in open_codes}  # 全部是 0% 時改均分，避免除以 0
            total_weight = float(len(open_codes))
        distributed_this_round = 0.0
        for code in open_codes:
            share_of_surplus = remaining * weight_by_code[code] / total_weight
            add = min(share_of_surplus, remaining_rooms[code])
            adjusted[code] = adjusted.get(code, 0.0) + add
            remaining_rooms[code] -= add
            distributed_this_round += add
        remaining -= distributed_this_round
    return adjusted


def apply_hold_signal_gate(
    allocation: dict,
    signal_analysis: dict,
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    exempt_codes: set[str],
    ineligible_buy_codes: set[str],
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

    adjusted, surplus = cap_hold_signals_at_current(
        allocation, signal_analysis, current_holdings, market_data, account_value, exempt_codes
    )
    if surplus <= 0:
        return adjusted

    # 轉給 BUY 最多補到目標投資比例，不能把現金壓到安全水位以下——回放實測沒有這條
    # 上限時，10/02 現金只剩 0.2%、10/05 現金變負數，整組觸發 100% 現金保底。
    room_to_investment_target = max(settings.TARGET_INVESTMENT_RATIO - sum(adjusted.values()), 0.0)
    surplus = min(surplus, room_to_investment_target)

    buy_codes = [
        code
        for code, signal in signal_analysis.items()
        if signal.get("action") == BUY and code in adjusted and code not in ineligible_buy_codes
    ]
    rooms = {code: _buy_signal_room(code, adjusted, current_holdings, market_data, account_value) for code in buy_codes}
    return _fill_pro_rata(adjusted, rooms, surplus)


def apply_buy_signal_floor(
    allocation: dict, signal_analysis: dict, current_holdings: dict, market_data: dict, account_value: float
) -> dict:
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
        if signal_analysis.get(code, {}).get("action") != BUY:
            continue
        current_pct = _current_allocation_pct(code, current_holdings, market_data, account_value)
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
       stock_selection/semiconductor_risk_off_rebalance_backtest.py 校準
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

    capped = {}
    for code, value in allocation.items():
        limit = settings.TSMC_ALLOCATION_LIMIT if code == settings.TSMC_STOCK_CODE else settings.OTHER_STOCK_ALLOCATION_LIMIT
        capped[code] = min(value, limit)
    return capped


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

    ranking = sorted(adjusted, key=lambda c: adjusted[c], reverse=True)
    remaining = abs(gap)

    if gap < 0:
        for code in ranking:
            if remaining <= 0:
                break
            trim = min(adjusted[code], remaining)
            adjusted[code] -= trim
            remaining -= trim
    else:
        for code in ranking:
            if remaining <= 0:
                break
            limit = (
                settings.TSMC_ALLOCATION_LIMIT
                if code == settings.TSMC_STOCK_CODE
                else settings.OTHER_STOCK_ALLOCATION_LIMIT
            )
            room = max(limit - adjusted[code], 0.0)
            add = min(room, remaining)
            adjusted[code] += add
            remaining -= add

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
        limit = (
            settings.TSMC_ALLOCATION_LIMIT
            if code == settings.TSMC_STOCK_CODE
            else settings.OTHER_STOCK_ALLOCATION_LIMIT
        )
        adjusted[code] = min(adjusted[code], limit * settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO)
    return adjusted


def calculate_target_shares(allocation_pct: float, account_value: float, order_sizing_price: float) -> int:
    """目標股數 = 張數（1000股/張）x 1000（步驟 6，向下取整到整張，零頭留在現金）。

    台股現股交易只能以「張」為單位下單，不能零股交易（見
    settings.SHARES_PER_LOT、prompts/compliance_checker.txt「有零股？NO → PASS」）。

    order_sizing_price 要傳「前一日收盤價」，不是當日成交均價——D-Plan 官方下單
    公式明定：目標股數 = floor(target_weight × 前日淨值 ÷ 前日收盤價 ÷ 1000) x
    1000。均價是收盤後才存在的數字，寫這筆委託的當下（盤前）根本抓不到，不能拿
    來算要送出去的股數；均價只用在事後結算這筆委託實際花了/收了多少現金（見
    build_allocation_plan() 的 settlement_price、utils/portfolio_writer.py），
    跟這裡算「要下多少股」是兩件事。NAV 用的當日收盤價又是另一件事，見
    compute_next_account_value()。
    """

    # order_sizing_price != order_sizing_price 是 NaN 的判斷式（NaN 是唯一不等於自己的浮點數）。
    # NaN <= 0 會是 False，單靠上面那個條件擋不住髒資料，之後 int(NaN) 會直接噴例外。
    if order_sizing_price <= 0 or order_sizing_price != order_sizing_price:
        return 0
    lot_cost = order_sizing_price * settings.SHARES_PER_LOT
    target_lots = int((allocation_pct * account_value) // lot_cost)
    return target_lots * settings.SHARES_PER_LOT


def allocate_shares_with_shared_pool(
    final_allocation: dict, market_data: dict, account_value: float
) -> dict[str, int]:
    """把配置%換算成股數，但不是逐檔各算各的——高單價股票先搶，共用一個資金池。

    【2026-09-25 修正】calculate_target_shares() 逐檔獨立計算，某檔股票的配置%
    偏薄時（候選股一多，每檔分到的%本來就小），乘上股價換算張數常常捨去成0，
    這筆錢卻沒有流去別的股票，直接變回閒置現金——高單價股票（例如3529力旺
    每張要273萬元）特別容易踩到這個問題，實測案例造成現金閒置到47%。

    解法：把全部股票「理論上該花的錢」（各自配置% × 帳戶淨值）加總成一個共用
    資金池，按股價（=每張成本）由貴到便宜排序，依序搶額度——這是標準的「大件
    優先」貪婪演算法（bin packing常見解法）：便宜股票就算分到很薄的%，也大概率
    湊得到一張；貴的股票如果排到最後才輪到，前面便宜股票七折八扣把預算吃光，
    就真的一張都買不到。貴的先搶，才不會被便宜股票的零頭擠掉。

    每檔股票只保證「至少買到自己配置%換算出來的張數，最少1張」，不會因為池子
    有剩錢就超買——池子只是用來讓「原本會被自己那份配置捨去成0」的股票，能
    借到足夠買1張的額度，不是重新分配全部資金。配置%<=0的股票（例如SELL訊號
    降到0）不搶額度，維持0股，交給後面正常產生SELL委託出清。

    Args:
        final_allocation: {code: allocation_pct}，Allocator算好的最終配置%。
        market_data: {code: indicators}，要用 indicators["order_sizing_close"]（前一日
            收盤價，跟 calculate_target_shares() 用同一個時間點基準）。
        account_value: 前一日收盤淨值。

    Returns:
        {code: target_shares}，final_allocation 裡的每個代碼都會有一筆（查不到
        market_data 或配置%<=0的都是0）。
    """

    priced_codes = [
        code for code in final_allocation if final_allocation[code] > 0 and code in market_data
    ]
    order_sizing_prices = {code: market_data[code]["order_sizing_close"] for code in priced_codes}

    remaining_budget = sum(final_allocation[code] * account_value for code in priced_codes)

    ranked_codes = sorted(priced_codes, key=lambda code: order_sizing_prices[code], reverse=True)

    target_shares: dict[str, int] = {code: 0 for code in final_allocation}
    for code in ranked_codes:
        price = order_sizing_prices[code]
        own_ideal_shares = calculate_target_shares(final_allocation[code], account_value, price)
        if price <= 0 or price != price:  # NaN/非正股價，沿用 calculate_target_shares 的防呆判斷
            continue
        lot_cost = price * settings.SHARES_PER_LOT
        own_ideal_lots = own_ideal_shares // settings.SHARES_PER_LOT
        affordable_lots = int(remaining_budget // lot_cost)
        target_lots = min(max(own_ideal_lots, 1), affordable_lots)
        target_shares[code] = target_lots * settings.SHARES_PER_LOT
        remaining_budget -= target_lots * lot_cost

    return target_shares


MIN_TRACED_ALLOCATION_CHANGE = 0.0005  # 權重變動小於 0.05% 不記，避免浮點雜訊


class AllocationTrace:
    """記錄每一步配置調整讓哪幾檔權重變了多少（2026-10-14）。

    Allocator 是純程式計算、不產生文字，D-Plan 的推論原本只能搬 Selector／Strategist
    的文字——10/13 練習 1605 推論寫「續抱原部位」，實際卻因半導體防禦輪動被加碼 363 張，
    推論與委託矛盾（比賽辦法：交易決策與交易行為不一致，抽檢記警告）。有了逐步紀錄，
    D-Plan 才能從實際決策反推原因。只記錄，不改變任何計算結果。
    """

    def __init__(self) -> None:
        self.adjustments: dict[str, list[dict]] = {}
        self._previous: dict[str, float] = {}

    def record(self, reason: str, allocation: dict[str, float]) -> None:
        for code in set(self._previous) | set(allocation):
            delta = allocation.get(code, 0.0) - self._previous.get(code, 0.0)
            if abs(delta) >= MIN_TRACED_ALLOCATION_CHANGE:
                self.adjustments.setdefault(code, []).append({"reason": reason, "delta": round(delta, 6)})
        self._previous = dict(allocation)


NO_TRADE_BAND_NOTE = "調整金額小於淨值 {band:.0%}（容忍區間），維持原股數，省手續費"
DEFERRED_CHANGE_NOTE = "當日調整超過 {limit} 檔（D-Plan 上限），重要性較低，延到之後再調整"


def _is_over_single_stock_limit(code: str, current_shares: int, price: float, account_value: float) -> bool:
    return account_value > 0 and current_shares * price / account_value > limit_for(code) + settings.ROUNDING_TOLERANCE


def apply_no_trade_band(
    target_shares_by_code: dict[str, int],
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    sell_signal_codes: set[str],
) -> tuple[dict[str, int], list[str]]:
    """容忍區間：已持有、只是加減碼、調整金額 < 淨值 × NO_TRADE_BAND_PCT 的股票維持原股數。

    一律照做、不受容忍區間限制的例外：新買（原本 0 股）、出清（目標 0 股）、
    Strategist 的賣出訊號（停損／趨勢反轉／超買減碼是策略決定，不是權重漂移）、
    目前部位已超過單股上限（要減回來，不能因為差額小就放著）。

    Returns:
        (調整後的目標股數, 因容忍區間維持原股數的代號)
    """

    adjusted = dict(target_shares_by_code)
    held_codes: list[str] = []
    band_amount = settings.NO_TRADE_BAND_PCT * account_value
    for code, target_shares in target_shares_by_code.items():
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        if current_shares == 0 or target_shares == 0 or target_shares == current_shares:
            continue
        if code in sell_signal_codes:
            continue
        price = market_data.get(code, {}).get("order_sizing_close")
        if not price or account_value <= 0:
            continue
        if _is_over_single_stock_limit(code, current_shares, price, account_value):
            continue
        if abs(target_shares - current_shares) * price < band_amount:
            adjusted[code] = current_shares
            held_codes.append(code)
    return adjusted, held_codes


def cap_daily_changes(
    target_shares_by_code: dict[str, int],
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    sell_signal_codes: set[str],
) -> tuple[dict[str, int], list[str]]:
    """當天要動的股票超過 DPLAN_MAX_DAILY_CHANGES 檔時，重要性低的維持原股數、延到之後。

    重要性由高到低：Strategist 賣出訊號 → 修正單股超限 → 出清 → 新買 → 加減碼；
    同一類裡調整金額大的優先（影響大的先做）。

    Returns:
        (調整後的目標股數, 被延後的代號)
    """

    def current_shares_of(code: str) -> int:
        return current_holdings.get(code, {}).get("shares", 0)

    changed_codes = [code for code, target in target_shares_by_code.items() if target != current_shares_of(code)]
    if len(changed_codes) <= settings.DPLAN_MAX_DAILY_CHANGES:
        return dict(target_shares_by_code), []

    def priority(code: str) -> tuple[int, float]:
        current_shares, target_shares = current_shares_of(code), target_shares_by_code[code]
        price = market_data.get(code, {}).get("order_sizing_close") or 0.0
        if code in sell_signal_codes:
            category = 0
        elif _is_over_single_stock_limit(code, current_shares, price, account_value):
            category = 1
        elif target_shares == 0:
            category = 2
        elif current_shares == 0:
            category = 3
        else:
            category = 4
        return category, -abs(target_shares - current_shares) * price

    ranked_codes = sorted(changed_codes, key=priority)
    deferred_codes = ranked_codes[settings.DPLAN_MAX_DAILY_CHANGES :]
    adjusted = dict(target_shares_by_code)
    for code in deferred_codes:
        adjusted[code] = current_shares_of(code)
    return adjusted, deferred_codes


def calculate_transaction_fee(trade_action: str, trade_value: float) -> float:
    """交易成本：手續費買賣雙邊都收，證交稅只有賣出收（主辦方用牌告費率算 NAV，
    見 settings.BROKERAGE_FEE_RATE / SECURITIES_TRANSACTION_TAX_RATE）。
    """

    if trade_action == BUY:
        return trade_value * settings.BROKERAGE_FEE_RATE
    if trade_action == SELL:
        return trade_value * (settings.BROKERAGE_FEE_RATE + settings.SECURITIES_TRANSACTION_TAX_RATE)
    return 0.0


def build_allocation_plan(
    final_allocation: dict,
    market_data: dict,
    current_holdings: dict,
    account_value: float,
    current_cash: float,
    stock_details: dict,
    sell_signal_codes: set[str] | None = None,
    adjustment_trace: dict[str, list[dict]] | None = None,
) -> tuple[dict, dict]:
    """把最終配置百分比換算成股數與交易方向，回傳 (allocation_plan, summary)。

    股數換算完先套容忍區間（apply_no_trade_band），再套每日調整上限
    （cap_daily_changes）。被維持原股數的股票，final_allocation 改記實際持股權重
    （前日收盤價計），合規檢查與 D-Plan 看到的才是真的持股，不是沒執行的目標。

    這裡刻意分兩種價格用，時間點不同、不能混用：
    - order_sizing_price（前一日收盤價）：算 target_shares，即 D-Plan 要送出去
      的委託股數，對應官方下單公式的「前日收盤價」。
    - settlement_price（當日成交均價）：算 trade_cost/transaction_fee 跟現金
      流水帳——這是官方規定的「當日交易的成交價格」，收盤後才會知道，只能用在
      事後結算，不能用在算要下多少股。
    現金流水帳用 current_cash（交易前的現金）當起點做正規記帳，不是用
    account_value 反推。
    """

    allocation_plan = {}
    total_buy_cost = 0.0
    total_sell_proceeds = 0.0
    total_transaction_fees = 0.0

    sell_signal_codes = sell_signal_codes or set()
    target_shares_by_code = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    target_shares_by_code, band_held_codes = apply_no_trade_band(
        target_shares_by_code, current_holdings, market_data, account_value, sell_signal_codes
    )
    target_shares_by_code, deferred_codes = cap_daily_changes(
        target_shares_by_code, current_holdings, market_data, account_value, sell_signal_codes
    )
    policy_notes = {code: NO_TRADE_BAND_NOTE.format(band=settings.NO_TRADE_BAND_PCT) for code in band_held_codes}
    policy_notes.update(
        {code: DEFERRED_CHANGE_NOTE.format(limit=settings.DPLAN_MAX_DAILY_CHANGES) for code in deferred_codes}
    )

    for code, allocation_pct in final_allocation.items():
        indicators = market_data.get(code)
        if not indicators:
            continue
        settlement_price = indicators["average_price"]
        target_shares = target_shares_by_code.get(code, 0)
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        shares_to_trade = target_shares - current_shares
        trade_action = BUY if shares_to_trade > 0 else SELL if shares_to_trade < 0 else HOLD
        trade_value = abs(shares_to_trade) * settlement_price
        transaction_fee = calculate_transaction_fee(trade_action, trade_value)
        if code in policy_notes and account_value:
            allocation_pct = current_shares * indicators["order_sizing_close"] / account_value

        if trade_action == BUY:
            total_buy_cost += trade_value
        elif trade_action == SELL:
            total_sell_proceeds += trade_value
        total_transaction_fees += transaction_fee

        allocation_plan[code] = {
            "final_allocation": round(allocation_pct, 4),
            "target_shares": target_shares,
            "current_holding": current_shares,
            "shares_to_trade": shares_to_trade,
            "trade_action": trade_action,
            "trade_cost": round(trade_value, 2),
            "transaction_fee": round(transaction_fee, 2),
            "reasoning": policy_notes.get(code) or stock_details.get(code, {}).get("reason", "依配置公式計算"),
            "adjustments": (adjustment_trace or {}).get(code, []),
            "policy_note": policy_notes.get(code),
        }

    total_final_allocation = sum(item["final_allocation"] for item in allocation_plan.values())
    final_cash = current_cash - total_buy_cost + total_sell_proceeds - total_transaction_fees
    summary = {
        "total_stocks": len([p for p in allocation_plan.values() if p["target_shares"] > 0]),
        "total_final_allocation": round(total_final_allocation, 4),
        "total_buy_cost": round(total_buy_cost, 2),
        "total_sell_proceeds": round(total_sell_proceeds, 2),
        "total_transaction_fees": round(total_transaction_fees, 2),
        "final_cash": round(final_cash, 2),
        "cash_ratio": round(final_cash / account_value, 4) if account_value else 0.0,
        "no_trade_band_codes": sorted(band_held_codes),
        "deferred_codes": sorted(deferred_codes),
    }
    return allocation_plan, summary


class AllocatorAgent(BaseAgent):
    name = "allocator"

    def __init__(self, layer2_scores_loader=load_layer2_scores) -> None:
        """layer2_scores_loader 預設走正式的 load_layer2_scores()（讀真實的
        stock_selection/output/layer2_candidates.csv）；測試注入假分數用。
        （2026-09-29 為軌道二乾淨雙軌加入，雙軌已於 2026-10-12 退役。）
        """

        self._layer2_scores_loader = layer2_scores_loader

    def run(self, state: PipelineState) -> dict:
        signal_analysis = state["signal_analysis"]
        confidences = {code: s["confidence"] for code, s in signal_analysis.items()}
        selected_stocks = list(signal_analysis.keys())

        layer2_scores = self._layer2_scores_loader()
        return_weights = {code: calculate_layer2_score_weight(code, layer2_scores) for code in selected_stocks}
        trace = AllocationTrace()  # 記下每一步調整讓哪幾檔權重變了多少，D-Plan 推論據此說明交易原因
        allocation = calculate_base_allocation(return_weights, selected_stocks)
        trace.record("selection_score", allocation)
        allocation = apply_confidence_adjustment(allocation, confidences)
        trace.record("confidence", allocation)
        pre_signal_allocation = allocation
        allocation = apply_signal_adjustment(
            allocation, signal_analysis, state["current_holdings"], state["market_data"], state["account_value"]
        )
        trace.record("signal", allocation)
        # SELL訊號釋出的資金，第一輪就分給BUY/HOLD訊號的股票，不要每天都靠Compliance
        # 的現金反饋才補回去（見 apply_freed_cash_to_buy_signals() 的說明）。
        allocation = apply_freed_cash_to_buy_signals(
            pre_signal_allocation, allocation, signal_analysis, state["current_holdings"]
        )
        trace.record("freed_cash", allocation)
        # 防止非賣出訊號的股票單日配置跳動過大（見apply_daily_allocation_shift_cap說明），
        # 要在SELL訊號/風控override都套用完「目標」之後，但在那些機制本身的執行之前，
        # 所以放在這裡——SELL的股票已經在上面apply_signal_adjustment算完目標，這裡跳過它們。
        allocation = apply_daily_allocation_shift_cap(
            allocation, signal_analysis, state["current_holdings"], state["market_data"], state["account_value"]
        )
        trace.record("shift_cap", allocation)
        if settings.ALLOCATOR_BUY_LOCK_ENABLED:
            allocation = apply_buy_signal_floor(
                allocation, signal_analysis, state["current_holdings"], state["market_data"], state["account_value"]
            )
            trace.record("buy_lock", allocation)

        risk_off_active = state.get("semiconductor_risk_off", {}).get("active", False)
        sector_by_code = {c["code"]: c.get("sector", "未分類") for c in state.get("candidate_pool", [])}
        if risk_off_active:
            allocation = apply_semiconductor_risk_off_adjustment(allocation, sector_by_code)
            trace.record("risk_off", allocation)

        adjustment_history = {
            "initial_allocation": True,
            "risk_adjusted": False,
            "compliance_adjusted": False,
            "semiconductor_risk_off_applied": risk_off_active,
            "retry_count": 0,
        }
        stock_count_added_codes: set[str] = set()  # 合規補檔數加進來的股票，HOLD 閘門不砍
        semiconductor_codes_during_risk_off = {
            code for code, sector in sector_by_code.items() if sector == settings.SEMICONDUCTOR_SECTOR_NAME
        } if risk_off_active else set()

        # HOLD 閘門跑兩次（#6）：這裡先跑，反饋調整（補檔數、現金）才看得到真實的配置——
        # 回放 10/16 實測：閘門只在最後跑時，補檔數算成 21 檔不用補，閘門歸零後只剩 17 檔。
        # 最後再跑一次，攔住現金反饋加回 HOLD 的錢。
        allocation = apply_hold_signal_gate(
            allocation,
            signal_analysis,
            state["current_holdings"],
            state["market_data"],
            state["account_value"],
            exempt_codes=set(),
            ineligible_buy_codes=semiconductor_codes_during_risk_off,
        )
        trace.record("hold_gate", allocation)

        feedback_source = state.get("pending_feedback_source")
        if feedback_source == "risk":
            suggested_adjustments = state["risk_assessment"].get("suggested_adjustments", {})
            allocation = apply_risk_feedback(allocation, suggested_adjustments)
            trace.record("risk_feedback", allocation)

            # apply_risk_feedback() 故意跳過 "cash"（見它的註解），這裡才是真正處理的地方。
            # risk_checker.build_suggested_adjustments() 的 cash 建議用的 key 是
            # "suggested"，apply_cash_feedback() 讀的是 "target"，兩個 key 名字不一樣，
            # 之前這裡完全沒呼叫 apply_cash_feedback，導致 Risk Checker 的現金不足
            # 反饋被靜默丟掉，Allocator 收到反饋也不會真的增加現金比例。
            # 維度3（持股結構）原本完全沒接：風險評分因為檔數不在範圍內或平均持股
            # 太小而扣分時，Allocator 不知道要加減幾檔，重試2次都是空轉。重用
            # decide_stock_list_by_rules()，跟 Compliance 那邊處理檔數是同一套邏輯。
            stock_count_adjustment = suggested_adjustments.get("stock_count_adjustment")
            if stock_count_adjustment:
                list_decision = decide_stock_list_by_rules(
                    stock_count_adjustment, allocation, state["candidate_pool"], state["market_data"]
                )
                allocation = apply_stock_list_changes(
                    allocation, list_decision["stocks_to_add"], list_decision["stocks_to_remove"]
                )
                stock_count_added_codes.update(list_decision["stocks_to_add"])
                trace.record("stock_count", allocation)

            cash_adjustment = suggested_adjustments.get("cash")
            if cash_adjustment:
                allocation = apply_cash_feedback(allocation, {"target": cash_adjustment["suggested"]})
                trace.record("cash", allocation)

            adjustment_history["risk_adjusted"] = True
            adjustment_history["retry_count"] = state.get("risk_attempt", 0)
        elif feedback_source == "compliance":
            feedback_to_allocator = state["compliance_check"].get("feedback_to_allocator", {})

            # 先處理候選池外的股票（直接移除），再處理檔數——這樣 stock_count
            # 用的「目前檔數」才是移除之後的真實數字，不是移除前的舊快照。
            stock_range_adjustment = feedback_to_allocator.get("stock_range_adjustment")
            if stock_range_adjustment:
                allocation = apply_stock_list_changes(
                    allocation, [], stock_range_adjustment["out_of_range_codes"]
                )
                trace.record("stock_range", allocation)

            stock_count_adjustment = feedback_to_allocator.get("stock_count_adjustment")
            if stock_count_adjustment:
                list_decision = decide_stock_list_by_rules(
                    stock_count_adjustment, allocation, state["candidate_pool"], state["market_data"]
                )
                allocation = apply_stock_list_changes(
                    allocation, list_decision["stocks_to_add"], list_decision["stocks_to_remove"]
                )
                stock_count_added_codes.update(list_decision["stocks_to_add"])
                trace.record("stock_count", allocation)

            # Active Share 調整要在 cash_adjustment 之前：降低重疊股權重會釋出
            # 資金，讓 apply_cash_feedback 在同一輪就能把釋出的資金依現有邏輯
            # 重新分配掉，不用等下一次重試。
            active_share_adjustment = feedback_to_allocator.get("active_share_adjustment")
            if active_share_adjustment:
                allocation = apply_active_share_feedback(allocation, active_share_adjustment)
                trace.record("active_share", allocation)

            # 單股超限調整理由跟Active Share一樣要排在cash_adjustment之前：降低權重會
            # 釋出資金，讓apply_cash_feedback能在同一輪就把釋出的資金重新分配掉。
            overage_adjustment = feedback_to_allocator.get("single_stock_overage_adjustment")
            if overage_adjustment:
                allocation = apply_single_stock_overage_feedback(allocation, overage_adjustment)
                trace.record("single_stock_overage", allocation)

            cash_adjustment = feedback_to_allocator.get("cash_adjustment")
            if cash_adjustment:
                allocation = apply_cash_feedback(allocation, cash_adjustment)
                trace.record("cash", allocation)

            adjustment_history["compliance_adjusted"] = True
            adjustment_history["retry_count"] = state.get("compliance_attempt", 0)

        # 第二次 HOLD 閘門：攔住反饋調整（現金反饋加碼占比最高的股票）加回 HOLD 的錢
        allocation = apply_hold_signal_gate(
            allocation,
            signal_analysis,
            state["current_holdings"],
            state["market_data"],
            state["account_value"],
            exempt_codes=stock_count_added_codes,
            ineligible_buy_codes=semiconductor_codes_during_risk_off,
        )
        trace.record("hold_gate", allocation)

        allocation = enforce_allocation_caps(allocation)
        trace.record("allocation_cap", allocation)

        allocation_plan, summary = build_allocation_plan(
            allocation,
            state["market_data"],
            state["current_holdings"],
            state["account_value"],
            state["current_cash"],
            state["stock_details"],
            sell_signal_codes={
                code for code, signal in state.get("signal_analysis", {}).items() if signal.get("action") == SELL
            },
            adjustment_trace=trace.adjustments,
        )

        basic_check = {
            "calculation_valid": True,
            "cash_not_negative": summary["final_cash"] >= 0,
            "extreme_values": summary["total_final_allocation"] > 2.5,
            "ready_for_risk_check": True,
        }

        return {
            "allocation_plan": allocation_plan,
            "allocation_summary": summary,
            "adjustment_history": adjustment_history,
            "basic_check": basic_check,
        }
