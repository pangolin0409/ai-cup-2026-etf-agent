"""官方持股結算對帳（D-Plan 撰寫指南第⑥節：賣出股數超過實際持有股數，整份
D-Plan 直接被拒收 C13）。

指南要求每天繳交前先查系統結算後的官方持股（`GET /api/portfolio/holdings/`
或參賽者後台），拿那個數字當賣出股數上限——但指南本身只給了一段裸路徑，沒有
host、沒有認證方式，目前接不上真的 API。這個模組先把介面留著：拿不到真資料
就回傳 None，呼叫端（utils/dplan_writer.py）退回用自己 roll_forward 的內部
帳本（data/current_portfolio.json）當賣出上限，並且要在產出的 D-Plan 附近留下
「這筆賣出上限依內部帳本、非官方結算資料」的註記，避免之後忘記這塊還沒真的
接上。等拿到主辦方的 base URL / 認證方式後，把 fetch_official_holdings() 的
內容換成真的 HTTP 呼叫即可，呼叫端不用改。
"""


def fetch_official_holdings(date: str) -> dict | None:
    """讀官方結算後的持股，回傳 {code: shares} 或 None（查不到/還沒接上）。

    Args:
        date: 交易日，格式 YYYY-MM-DD。

    Returns:
        None：主辦方尚未提供 base URL / 認證方式，呼叫端應 fallback 用內部帳本。
    """

    return None
