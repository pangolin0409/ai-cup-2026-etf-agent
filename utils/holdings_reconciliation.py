"""官方持股結算對帳（D-Plan 撰寫指南第⑥節：賣出股數超過實際持有股數，整份
D-Plan 直接被拒收 C13）。

指南 v4.0 曾列出 `GET /api/portfolio/holdings/`，但從沒給 host/認證方式；
v4.2 已把這支 API 從指南拿掉，改成只能到參賽者後台的「庫存明細」人工查看
系統結算後的持股。所以這裡沒有程式化的官方資料來源，fetch_official_holdings()
固定回傳 None，呼叫端（utils/dplan_writer.py）用自己 roll_forward 的內部帳本
（data/current_portfolio.json）當賣出上限；main.py 產出 D-Plan 後會提醒繳交前
人工核對後台庫存。介面保留著，主辦方日後若再開放 API，只要換掉這個函式內容，
呼叫端不用改。
"""


def fetch_official_holdings(date: str) -> dict | None:
    """讀官方結算後的持股，回傳 {code: shares} 或 None（拿不到官方資料）。

    Args:
        date: 交易日，格式 YYYY-MM-DD。

    Returns:
        None：v4.2 起主辦方不提供持股查詢 API，呼叫端應 fallback 用內部帳本，
        並在繳交前人工到後台「庫存明細」核對。
    """

    return None
