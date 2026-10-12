"""
單股超限5天寬限期：比賽辦法第六節第(十三)點註3——單一持股超過淨值上限
（台積電25%、其他10%）時，主辦方會先查原因：

- 因「加碼交易」造成超限 → 當日即記警告一次
- 因「價格波動」造成超限（例如某檔股票從100元漲到110元，被動超過規定）→ 有5個交易日
  可以自行減碼調整，若第6個交易日仍超過規定比例，才記警告一次

這裡算的是「目前實際持有部位，按最新收盤價換算的市值占淨值比例」（current_holdings ×
order_sizing_close ÷ account_value），跟 agents/compliance_checker.py 既有的
check_single_stock_limit() 不是同一件事——那個檢查的是「即將送出的目標權重」，因為
Allocator 的 enforce_allocation_caps() 一定會把目標權重卡在上限以內，那個檢查在正常
流程裡幾乎不可能真的FAIL；這裡要抓的是「現有部位光靠股價自己漲，就已經超標」這種
enforce_allocation_caps() 管不到的情況（它只管未來的下單目標，不會逼你賣掉現有部位）。

「加碼」的判斷：看 allocation_plan 裡今天這檔股票的 shares_to_trade 是不是 > 0——
今天如果有主動買進，不管是不是造成/加重超標，都不適用寬限期，直接算違規。

需要跨天記住「這檔股票是哪一天開始超標的」，所以 tracker 是持久化到硬碟的
{code: {"over_since": "YYYY-MM-DD"}}，靠 config.settings.SINGLE_STOCK_OVERAGE_TRACKER_PATH
存讀。
"""

import json

from config import settings
from utils.trading_calendar import is_on_or_after_competition_start, list_trading_days


def load_overage_tracker() -> dict:
    """讀取超限追蹤紀錄，檔案不存在（例如第一次跑）就回傳空字典，不當成錯誤。

    超標起始日在正賽開始日之前（練習期部位）的紀錄不計入，寬限期從正賽重新算。
    """

    path = settings.SINGLE_STOCK_OVERAGE_TRACKER_PATH
    if not path.exists():
        return {}
    with open(path, encoding="utf-8") as f:
        tracker = json.load(f)
    return {
        code: entry for code, entry in tracker.items() if is_on_or_after_competition_start(entry["over_since"])
    }


def save_overage_tracker(tracker: dict) -> None:
    settings.SINGLE_STOCK_OVERAGE_TRACKER_PATH.parent.mkdir(parents=True, exist_ok=True)
    settings.SINGLE_STOCK_OVERAGE_TRACKER_PATH.write_text(
        json.dumps(tracker, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def limit_for(code: str) -> float:
    """單股上限：台積電25%，其他10%。"""

    return settings.TSMC_ALLOCATION_LIMIT if code == settings.TSMC_STOCK_CODE else settings.OTHER_STOCK_ALLOCATION_LIMIT


def calculate_actual_weight(code: str, current_holdings: dict, market_data: dict, account_value: float) -> float:
    """目前實際持有部位（今天開盤前，交易還沒發生）按最新收盤價換算的市值占淨值比例。

    用 order_sizing_close（跟 Allocator 算下單股數同一個時間點基準），不是還不存在的
    當日均價——這個檢查發生在寫D-Plan當下（T-1晚上），只有前一日收盤價可以用。
    """

    if account_value <= 0:
        return 0.0
    shares = current_holdings.get(code, {}).get("shares", 0)
    price = market_data.get(code, {}).get("order_sizing_close")
    if shares <= 0 or price is None:
        return 0.0
    return (shares * price) / account_value


def evaluate_single_stock_overage(
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    allocation_plan: dict,
    tracker: dict,
    date: str,
) -> dict:
    """核對每一檔目前持股是否超標，更新寬限期計時器，分類出三種情況。

    Returns:
        {
            "updated_tracker": {...}，這次核對完之後的最新追蹤狀態（要記得存回硬碟）,
            "immediate_violations": [今天有加碼、且加碼後部位超標的代碼]，當日即違規,
            "grace_period_codes": [價格波動造成超標、還在5個交易日寬限期內的代碼]，
                不算違規，但需要提醒/主動減碼,
            "expired_violations": [價格波動造成超標、已經超過5個交易日還沒調整回來的代碼]，
                第6個交易日才變成真違規,
        }
    """

    updated_tracker = dict(tracker)
    immediate_violations: list[str] = []
    grace_period_codes: list[str] = []
    expired_violations: list[str] = []

    for code, holding in current_holdings.items():
        if holding.get("shares", 0) <= 0:
            updated_tracker.pop(code, None)
            continue

        weight = calculate_actual_weight(code, current_holdings, market_data, account_value)
        if weight <= limit_for(code) + settings.ROUNDING_TOLERANCE:
            updated_tracker.pop(code, None)  # 已經不超標了，寬限期計時器重置
            continue

        shares_to_trade = allocation_plan.get(code, {}).get("shares_to_trade", 0)
        if shares_to_trade > 0:
            # 今天主動加碼造成/加重超標，不適用寬限期，直接算違規，計時器也不用留著
            immediate_violations.append(code)
            updated_tracker.pop(code, None)
            continue

        entry = updated_tracker.get(code)
        if entry is None:
            # 第一次發現超標（價格波動造成），從今天開始計算寬限期
            updated_tracker[code] = {"over_since": date}
            grace_period_codes.append(code)
        else:
            days_elapsed = len(list_trading_days(entry["over_since"], date))
            if days_elapsed > settings.SINGLE_STOCK_OVERAGE_GRACE_TRADING_DAYS:
                expired_violations.append(code)
            else:
                grace_period_codes.append(code)

    return {
        "updated_tracker": updated_tracker,
        "immediate_violations": immediate_violations,
        "grace_period_codes": grace_period_codes,
        "expired_violations": expired_violations,
    }
