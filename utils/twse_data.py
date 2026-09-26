"""
台灣證交所（TWSE）當日成交均價

初賽官方規則：個股當日交易的成交價格一律採用收盤後該個股的當日成交均價，
不是收盤價——收盤價只用在算 NAV（見官方公式 NAV = Σ持股張數x1000x收盤價
+ 現金，跟這條均價規則是兩件事，分別用在「淨值怎麼算」跟「今天交易用
什麼價格成交」）。

均價沒有現成的公開欄位可以直接拿，用 TWSE STOCK_DAY 端點的
「成交金額 ÷ 成交股數」精確算出來，這是官方定義的當日成交均價算法，
不是用開高低收去估的近似值。
"""

import requests

TWSE_STOCK_DAY_URL = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"
REQUEST_TIMEOUT_SECONDS = 10


def _fetch_month_data(stock_code: str, date: str) -> list[list[str]]:
    """抓 date 那個月份、該股票每個交易日的原始資料（TWSE 這個端點一次回傳整個月）。"""

    query_date = date.replace("-", "")
    response = requests.get(
        TWSE_STOCK_DAY_URL,
        params={"response": "json", "date": query_date, "stockNo": stock_code},
        timeout=REQUEST_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("stat") != "OK":
        return []
    return payload.get("data", [])


def _parse_roc_date(roc_date: str) -> str:
    """把 TWSE 用的民國日期（115/09/18）轉成西元格式（2026-09-18）。"""

    year, month, day = roc_date.split("/")
    return f"{int(year) + 1911}-{month}-{day}"


def load_average_price(stock_code: str, date: str) -> float | None:
    """算出一支股票在指定日期的當日成交均價 = 成交金額 / 成交股數。

    查不到資料（當天沒交易、股票代碼錯誤、API 失敗）回傳 None，呼叫端要
    自己決定 fallback（見 market_data.py 用收盤價當備援）。
    """

    try:
        rows = _fetch_month_data(stock_code, date)
    except (requests.RequestException, ValueError, KeyError):
        return None

    for row in rows:
        try:
            if _parse_roc_date(row[0]) != date:
                continue
            shares = float(row[1].replace(",", ""))
            amount = float(row[2].replace(",", ""))
        except (ValueError, IndexError):
            continue
        if shares <= 0:
            return None
        return round(amount / shares, 2)
    return None


def load_average_prices(stock_codes: list[str], date: str) -> dict[str, float]:
    """批次算出多支股票在指定日期的當日成交均價，查不到的股票直接不在回傳結果裡。"""

    prices: dict[str, float] = {}
    for code in stock_codes:
        price = load_average_price(code, date)
        if price is not None:
            prices[code] = price
    return prices
