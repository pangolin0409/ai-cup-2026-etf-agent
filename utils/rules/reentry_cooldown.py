"""
全賣後的冷卻期（#25）：一檔股票全部賣光後，settings.REENTRY_COOLDOWN_TRADING_DAYS
個交易日內不准再買回。

練習期真實案例：2303 10/13 停損全賣，10/15 又買回，10/16 再停損一次；6239 09/30
死叉全賣，10/02 又持有。賣光的股票不在持股清單裡，需要另外跨天記住「哪檔哪天
賣光」：tracker 是 {code: "YYYY-MM-DD"}（D-Plan 日期），存在記憶庫個股層的
sold_out_on（utils/settle/memory_store.py，全賣有成交才落定）。

只擋「沒持股時重新進場」；還有持股的加碼由 HALF_HOLD_ADD_ON_POLICY 管。
"""

from config import settings
from utils.runtime.trading_calendar import list_trading_days

FULL_SELL_AMOUNT = 1.0


def trading_days_since(exit_date: str, date: str) -> int:
    """exit_date 之後到 date（含）經過幾個交易日；同一天＝0。"""

    return len(list_trading_days(exit_date, date)) - 1


def is_in_reentry_cooldown(code: str, tracker: dict, date: str) -> bool:
    """全賣後第 1～N 個交易日都算冷卻中（N＝REENTRY_COOLDOWN_TRADING_DAYS）。"""

    exit_date = tracker.get(code)
    if exit_date is None:
        return False
    return trading_days_since(exit_date, date) <= settings.REENTRY_COOLDOWN_TRADING_DAYS


def update_reentry_cooldown_tracker(tracker: dict, signal_analysis: dict, date: str) -> dict:
    """丟掉冷卻期已過的紀錄，再記下今天決定全賣的股票。"""

    still_cooling = {code: exit_date for code, exit_date in tracker.items() if is_in_reentry_cooldown(code, tracker, date)}
    full_exits_today = {
        code: date
        for code, signal in signal_analysis.items()
        if signal.get("action") == "SELL"
        and signal.get("position_action", {}).get("sell_amount", 0.0) >= FULL_SELL_AMOUNT
    }
    return {**still_cooling, **full_exits_today}
