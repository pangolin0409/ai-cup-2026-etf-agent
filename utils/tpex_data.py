"""
台灣證券櫃買中心（TPEx，上櫃股票）當日成交均價

跟 utils/twse_data.py 服務同一個目的（初賽官方規則：個股當日交易價格一律用
收盤後該個股的當日成交均價），但上市股（TWSE）跟上櫃股（TPEx）是兩個不同
交易所、不同 API、資料格式也不一樣，分開兩個模組，不勉強共用一份程式碼。

TPEx 的 tpex_mainboard_daily_close_quotes 端點直接就有 "Average" 欄位（當日
成交均價），不用像 TWSE 那樣自己拿成交金額除以成交股數；但這個端點沒有歷史
日期查詢參數，永遠只回傳「今天」的快照（2026-09-24 實測確認）。這對主線
pipeline 沒有影響，因為每天的 D-Plan 本來就只需要當天的均價，不需要回溯查
歷史日期——跟 stock_selection/data_sources.py 踩過的「TPEx 只給今天」限制
是同一類資料源限制，不是這裡的 bug。
"""

import requests

TPEX_DAILY_CLOSE_QUOTES_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
REQUEST_TIMEOUT_SECONDS = 10


def load_average_prices(stock_codes: list[str]) -> dict[str, float]:
    """回傳「今天」的成交均價，{code: average_price}，查不到的股票不在結果裡。

    只接受今天，沒有 date 參數（見模組說明的資料源限制）；呼叫端
    （utils/market_data.py）只會在抓當天資料時用到這個函數，不影響實際用途。
    """

    if not stock_codes:
        return {}

    try:
        response = requests.get(TPEX_DAILY_CLOSE_QUOTES_URL, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        rows = response.json()
    except (requests.RequestException, ValueError):
        return {}

    wanted_codes = set(stock_codes)
    prices: dict[str, float] = {}
    for row in rows:
        code = row.get("SecuritiesCompanyCode")
        if code not in wanted_codes:
            continue
        try:
            prices[code] = float(row["Average"])
        except (KeyError, ValueError, TypeError):
            continue
    return prices
