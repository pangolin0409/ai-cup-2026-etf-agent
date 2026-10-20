"""
把最終配置%換算成委託股數，套容忍區間與每日檔數上限，算交易成本與交易後現金。

不做什麼：不改配置%；被容忍區間或上限擋下的股票維持原股數。
下游：allocation_plan、allocation_summary 給 Risk、Compliance、D-Plan。
不變量：股數整張；下單用前一日收盤價，成交金額用當日均價。
"""

from config import settings
from agents.allocator.snapshot import BUY, HOLD, SELL, PortfolioSnapshot
from utils.single_stock_overage import limit_for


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


NO_TRADE_BAND_NOTE = "調整金額小於淨值 {band:.0%}（容忍區間），維持原股數，省手續費"


DEFERRED_CHANGE_NOTE = "當日調整超過 {limit} 檔（D-Plan 上限），重要性較低，延到之後再調整"


def _is_over_single_stock_limit(code: str, current_shares: int, price: float, account_value: float) -> bool:
    return account_value > 0 and current_shares * price / account_value > limit_for(code) + settings.ROUNDING_TOLERANCE


def apply_no_trade_band(
    target_shares_by_code: dict[str, int], snapshot: PortfolioSnapshot
) -> tuple[dict[str, int], list[str]]:
    """容忍區間：已持有、只是加減碼、調整金額 < 淨值 × NO_TRADE_BAND_PCT 的股票維持原股數。

    一律照做、不受容忍區間限制的例外：新買（原本 0 股）、出清（目標 0 股）、
    Strategist 的賣出訊號（停損／趨勢反轉／超買減碼是策略決定，不是權重漂移）、
    目前部位已超過單股上限（要減回來，不能因為差額小就放著）。

    Returns:
        (調整後的目標股數, 因容忍區間維持原股數的代號)
    """

    account_value = snapshot.account_value
    sell_signal_codes = set(snapshot.codes_with(SELL))
    adjusted = dict(target_shares_by_code)
    held_codes: list[str] = []
    band_amount = settings.NO_TRADE_BAND_PCT * account_value
    for code, target_shares in target_shares_by_code.items():
        current_shares = snapshot.shares_of(code)
        if current_shares == 0 or target_shares == 0 or target_shares == current_shares:
            continue
        if code in sell_signal_codes:
            continue
        price = snapshot.market_data.get(code, {}).get("order_sizing_close")
        if not price or account_value <= 0:
            continue
        if _is_over_single_stock_limit(code, current_shares, price, account_value):
            continue
        if abs(target_shares - current_shares) * price < band_amount:
            adjusted[code] = current_shares
            held_codes.append(code)
    return adjusted, held_codes


def cap_daily_changes(
    target_shares_by_code: dict[str, int], snapshot: PortfolioSnapshot
) -> tuple[dict[str, int], list[str]]:
    """當天要動的股票超過 DPLAN_MAX_DAILY_CHANGES 檔時，重要性低的維持原股數、延到之後。

    重要性由高到低：Strategist 賣出訊號 → 修正單股超限 → 出清 → 新買 → 加減碼；
    同一類裡調整金額大的優先（影響大的先做）。

    Returns:
        (調整後的目標股數, 被延後的代號)
    """

    current_shares_of = snapshot.shares_of
    sell_signal_codes = set(snapshot.codes_with(SELL))
    changed_codes = [code for code, target in target_shares_by_code.items() if target != current_shares_of(code)]
    if len(changed_codes) <= settings.DPLAN_MAX_DAILY_CHANGES:
        return dict(target_shares_by_code), []

    def priority(code: str) -> tuple[int, float]:
        current_shares, target_shares = current_shares_of(code), target_shares_by_code[code]
        price = snapshot.market_data.get(code, {}).get("order_sizing_close") or 0.0
        if code in sell_signal_codes:
            category = 0
        elif _is_over_single_stock_limit(code, current_shares, price, snapshot.account_value):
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


def _price_order(code: str, target_shares: int, snapshot: PortfolioSnapshot) -> dict:
    """一檔股票的委託：股數差、方向，以及用當日成交均價算的成交金額與交易成本（未四捨五入）。"""

    current_shares = snapshot.shares_of(code)
    shares_to_trade = target_shares - current_shares
    trade_action = BUY if shares_to_trade > 0 else SELL if shares_to_trade < 0 else HOLD
    trade_value = abs(shares_to_trade) * snapshot.market_data[code]["average_price"]
    return {
        "current_shares": current_shares,
        "shares_to_trade": shares_to_trade,
        "trade_action": trade_action,
        "trade_value": trade_value,
        "transaction_fee": calculate_transaction_fee(trade_action, trade_value),
    }


def _summarize_plan(
    allocation_plan: dict, orders: list[dict], current_cash: float, account_value: float, held_codes: dict[str, list[str]]
) -> dict:
    """彙總委託：買賣金額、交易成本、交易後現金。金額用未四捨五入的委託加總，最後才四捨五入。"""

    total_buy_cost = sum(order["trade_value"] for order in orders if order["trade_action"] == BUY)
    total_sell_proceeds = sum(order["trade_value"] for order in orders if order["trade_action"] == SELL)
    total_transaction_fees = sum(order["transaction_fee"] for order in orders)
    total_final_allocation = sum(item["final_allocation"] for item in allocation_plan.values())
    final_cash = current_cash - total_buy_cost + total_sell_proceeds - total_transaction_fees
    return {
        "total_stocks": len([p for p in allocation_plan.values() if p["target_shares"] > 0]),
        "total_final_allocation": round(total_final_allocation, 4),
        "total_buy_cost": round(total_buy_cost, 2),
        "total_sell_proceeds": round(total_sell_proceeds, 2),
        "total_transaction_fees": round(total_transaction_fees, 2),
        "final_cash": round(final_cash, 2),
        "cash_ratio": round(final_cash / account_value, 4) if account_value else 0.0,
        "no_trade_band_codes": sorted(held_codes["no_trade_band"]),
        "deferred_codes": sorted(held_codes["deferred"]),
    }


def build_allocation_plan(
    final_allocation: dict,
    snapshot: PortfolioSnapshot,
    current_cash: float,
    stock_details: dict,
    adjustment_trace: dict[str, list[dict]] | None = None,
) -> tuple[dict, dict]:
    """把最終配置百分比換算成股數與交易方向，回傳 (allocation_plan, summary)。

    股數換算完先套容忍區間（apply_no_trade_band），再套每日調整上限
    （cap_daily_changes）。被維持原股數的股票，final_allocation 改記實際持股權重
    （前日收盤價計），合規檢查與 D-Plan 看到的才是真的持股，不是沒執行的目標。

    兩種價格時間點不同、不能混用：
    - 前一日收盤價（order_sizing_close）：算 target_shares，對應官方下單公式。
    - 當日成交均價（average_price）：算成交金額、交易成本與現金流水帳，收盤後才知道。
    現金流水帳從 current_cash（交易前的現金）起算，不用 account_value 反推。
    """

    target_shares_by_code = allocate_shares_with_shared_pool(final_allocation, snapshot.market_data, snapshot.account_value)
    target_shares_by_code, band_held_codes = apply_no_trade_band(target_shares_by_code, snapshot)
    target_shares_by_code, deferred_codes = cap_daily_changes(target_shares_by_code, snapshot)
    policy_notes = {code: NO_TRADE_BAND_NOTE.format(band=settings.NO_TRADE_BAND_PCT) for code in band_held_codes}
    policy_notes.update({code: DEFERRED_CHANGE_NOTE.format(limit=settings.DPLAN_MAX_DAILY_CHANGES) for code in deferred_codes})

    allocation_plan, orders = {}, []
    for code, allocation_pct in final_allocation.items():
        if not snapshot.market_data.get(code):
            continue
        if code in policy_notes and snapshot.account_value:
            allocation_pct = snapshot.current_weight(code)
        order = _price_order(code, target_shares_by_code.get(code, 0), snapshot)
        orders.append(order)
        allocation_plan[code] = {
            "final_allocation": round(allocation_pct, 4),
            "target_shares": target_shares_by_code.get(code, 0),
            "current_holding": order["current_shares"],
            "shares_to_trade": order["shares_to_trade"],
            "trade_action": order["trade_action"],
            "trade_cost": round(order["trade_value"], 2),
            "transaction_fee": round(order["transaction_fee"], 2),
            "reasoning": policy_notes.get(code) or stock_details.get(code, {}).get("reason", "依配置公式計算"),
            "adjustments": (adjustment_trace or {}).get(code, []),
            "policy_note": policy_notes.get(code),
        }

    held_codes = {"no_trade_band": band_held_codes, "deferred": deferred_codes}
    summary = _summarize_plan(allocation_plan, orders, current_cash, snapshot.account_value, held_codes)
    return allocation_plan, summary
