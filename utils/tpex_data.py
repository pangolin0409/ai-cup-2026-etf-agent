"""
台灣證券櫃買中心（TPEx，上櫃股票）當日成交均價

跟 utils/twse_data.py 服務同一個目的（初賽官方規則：個股當日交易價格一律用
收盤後該個股的當日成交均價），但上市股（TWSE）跟上櫃股（TPEx）是兩個不同
交易所、不同 API、資料格式也不一樣，分開兩個模組，不勉強共用一份程式碼。

TPEx 的 tpex_mainboard_daily_close_quotes 端點沒有歷史日期查詢參數，永遠只
回傳「今天」的快照（2026-09-24 實測確認）。這對主線 pipeline 沒有影響，
因為每天的 D-Plan 本來就只需要當天的均價，不需要回溯查歷史日期——跟
stock_selection/data_sources.py 踩過的「TPEx 只給今天」限制是同一類資料源
限制，不是這裡的 bug。

【2026-10-08修正】官方賽制問答澄清：當日成交均價要包含盤後定價交易——原本
直接讀 tpex_mainboard_daily_close_quotes 的"Average"欄位，但那個欄位只反映
一般盤（9:00-13:30），不含盤後定價交易時段（14:00-14:30）。查過TPEx自己的
OpenAPI swagger定義（www.tpex.org.tw/openapi/swagger.json），盤後定價交易
是完全獨立的一份報表（tpex_off_market，上櫃股票盤後定價行情），結構跟TWSE
的STOCK_DAY_ALL/BFT41U分離完全對應——改成自己用「成交股數÷成交金額」加總
兩份報表重新算，不再直接信任mainboard的Average欄位。

⚠️ 單位陷阱（跟TWSE那邊同一個坑，見utils/twse_data.py的說明，這裡也實測
驗證過）：tpex_off_market的「成交數量」單位是「張」（1張=1000股），
tpex_mainboard_daily_close_quotes的「成交股數」單位是「股」——直接加總會
差1000倍，見_fetch_after_hours_fixed_price_data()的換算。
"""

import requests

TPEX_DAILY_CLOSE_QUOTES_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_daily_close_quotes"
TPEX_AFTER_HOURS_FIXED_PRICE_URL = "https://www.tpex.org.tw/openapi/v1/tpex_off_market"
REQUEST_TIMEOUT_SECONDS = 10


def _fetch_after_hours_fixed_price_data() -> dict[str, tuple[float, float]]:
    """盤後定價交易是獨立報表（tpex_off_market），回傳 {代號: (成交股數, 成交金額)}
    （已經把張換算成股）；當天沒有盤後定價交易成交的股票不會出現在這份資料裡。

    跟 tpex_mainboard_daily_close_quotes 一樣沒有歷史日期參數，只能查「今天」。
    查不到資料就回傳空字典，不拋例外——盤後定價交易查不到時，均價退回只用
    一般盤的結果，不應該讓整個均價查詢失敗。
    """

    try:
        response = requests.get(TPEX_AFTER_HOURS_FIXED_PRICE_URL, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        rows = response.json()
    except (requests.RequestException, ValueError):
        return {}

    result: dict[str, tuple[float, float]] = {}
    for row in rows:
        code = row.get("SecuritiesCompanyCode")
        try:
            lots = float(row["TradeVolume"])  # 單位是「張」，不是「股」（見模組說明的單位陷阱）
            amount = float(row["TradeAmount"])
        except (KeyError, ValueError, TypeError):
            continue
        if code and lots > 0:
            result[code] = (lots * 1000, amount)  # 換算成股，才能跟mainboard的成交股數加總
    return result


def load_average_prices(stock_codes: list[str]) -> dict[str, float]:
    """回傳「今天」的成交均價 =
    (一般盤成交股數 + 盤後定價交易成交股數) / (一般盤成交金額 + 盤後定價交易成交金額)，
    {code: average_price}，查不到的股票不在結果裡。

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

    after_hours_data = _fetch_after_hours_fixed_price_data()

    wanted_codes = set(stock_codes)
    prices: dict[str, float] = {}
    for row in rows:
        code = row.get("SecuritiesCompanyCode")
        if code not in wanted_codes:
            continue
        try:
            regular_shares = float(row["TradingShares"])
            regular_amount = float(row["TransactionAmount"])
        except (KeyError, ValueError, TypeError):
            continue
        if regular_shares <= 0:
            continue
        after_hours_shares, after_hours_amount = after_hours_data.get(code, (0.0, 0.0))
        total_shares = regular_shares + after_hours_shares
        total_amount = regular_amount + after_hours_amount
        prices[code] = round(total_amount / total_shares, 2)
    return prices
