"""
交易日判斷

背景：yfinance 用日期區間查詢時，遇到非交易日不會報錯，而是悄悄回傳
「最後一筆可用資料」（例如查星期六，會拿到上星期五的收盤價當結果），
完全看不出來查詢的日期根本沒開盤。這個 bug 曾經讓整個開發過程用週末
日期測試了好幾輪卻沒發現，一直到改用 TWSE 均價 API（對不存在的交易日
老實回傳查無資料）才被抓出來。main.py 執行前先擋掉非交易日，不要讓
pipeline 帶著錯的資料跑下去。

擋週末（六、日）跟國定假日休市日兩種。國定假日沒有公式可以算——台灣證券
交易所的休市日曆每年公告，需要手動維護清單（見 config/settings.py 的
TWSE_MARKET_HOLIDAYS），目前只補了競賽期間會用到的日期。清單外的國定假日
如果誤跑到，TWSE 均價查詢會用收盤價 fallback 並且在 errors 留下記錄（見
market_data.py），不會讓 pipeline 崩潰，只是那天的均價數字會不準。
"""

from datetime import date as date_cls, timedelta

from config import settings

WEEKEND_WEEKDAYS = {5, 6}  # Python weekday()：星期六=5、星期日=6


def is_weekend(date_str: str) -> bool:
    """日期字串（YYYY-MM-DD）是不是週六或週日。"""

    return date_cls.fromisoformat(date_str).weekday() in WEEKEND_WEEKDAYS


def is_market_holiday(date_str: str) -> bool:
    """日期字串（YYYY-MM-DD）是不是台灣證券交易所公告的休市日（不含週末）。"""

    return date_str in settings.TWSE_MARKET_HOLIDAYS


def is_trading_day(date_str: str) -> bool:
    """是不是正常開盤日：不是週末、也不是國定假日休市日。"""

    return not is_weekend(date_str) and not is_market_holiday(date_str)


def list_trading_days(start_date: str, end_date: str) -> list[str]:
    """列出 [start_date, end_date] 範圍內（含頭尾）所有官方交易日，由早到晚排序。

    通用的日曆工具，供繳交天數統計（utils/rules/submission_tracker.py）與單股超限
    寬限期天數計算（utils/rules/single_stock_overage.py）共用，避免兩邊各寫一份重複邏輯。
    """

    current = date_cls.fromisoformat(start_date)
    end = date_cls.fromisoformat(end_date)
    trading_days = []
    while current <= end:
        date_str = current.isoformat()
        if is_trading_day(date_str):
            trading_days.append(date_str)
        current += timedelta(days=1)
    return trading_days


def previous_trading_day(date_str: str) -> str:
    """date_str 之前最近的一個官方交易日（不含 date_str 本身）。

    寫 T 日 D-Plan 前用來確認持倉已經結算到 T-1（見 utils/settle/settlement.py
    ensure_portfolio_settled_for_plan()）。休市日清單靠手動維護，清單漏列的
    國定假日會被當成交易日——那種情況會被擋下要求先結算一個根本沒開盤的日子，
    錯誤會很明顯，不會悄悄算錯。
    """

    current = date_cls.fromisoformat(date_str) - timedelta(days=1)
    while not is_trading_day(current.isoformat()):
        current -= timedelta(days=1)
    return current.isoformat()


def is_on_or_after_competition_start(date_str: str) -> bool:
    """date_str 是否在正賽開始日（settings.COMPETITION_START）當天或之後。

    跨日追蹤器（累積警告、Active Share 連續天數、單股超限寬限期）讀檔時用它
    濾掉練習期的紀錄：檔案保留當存檔，但練習期的警告／超標不能帶進正賽計數
    （例如練習期記了 2 次警告，正賽第一次違規就會被誤報成退賽）。
    """

    return date_str >= settings.COMPETITION_START


def next_trading_day(date_str: str) -> str:
    """date_str 之後最近的一個官方交易日（不含 date_str 本身）。"""

    current = date_cls.fromisoformat(date_str) + timedelta(days=1)
    while not is_trading_day(current.isoformat()):
        current += timedelta(days=1)
    return current.isoformat()
