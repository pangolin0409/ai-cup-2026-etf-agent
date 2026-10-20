"""
台灣證交所（TWSE）當日成交均價

初賽官方規則：個股當日交易的成交價格一律採用收盤後該個股的當日成交均價，
不是收盤價——收盤價只用在算 NAV（見官方公式 NAV = Σ持股張數x1000x收盤價
+ 現金，跟這條均價規則是兩件事，分別用在「淨值怎麼算」跟「今天交易用
什麼價格成交」）。

均價沒有現成的公開欄位可以直接拿，用 TWSE STOCK_DAY 端點的
「成交金額 ÷ 成交股數」精確算出來，這是官方定義的當日成交均價算法，
不是用開高低收去估的近似值。

【2026-10-08修正】官方賽制問答澄清：當日成交均價排除零股交易、鉅額交易，
但「包含」盤後定價交易（14:00-14:30的定價交易時段）。查過TWSE自己的
OpenAPI swagger定義（openapi.twse.com.tw/v1/swagger.json），盤後定價交易
是完全獨立的一份報表（BFT41U，集中市場盤後定價交易），有自己的成交數量/
成交金額欄位，不是STOCK_DAY的子集——原本只用STOCK_DAY算均價，等於漏算了
這塊量。零股、鉅額交易另外各自是獨立報表，本來就不在STOCK_DAY或BFT41U
裡，不用額外處理。

⚠️ 單位陷阱（實測驗證過，不是猜的）：BFT41U的「成交數量」單位是「張」
（1張=1000股），STOCK_DAY的「成交股數」單位是「股」——兩份報表單位不一樣，
直接加總會差1000倍。驗證方式：抓同一天同一檔股票，BFT41U的成交金額÷
(成交數量×1000) 會精確等於當天的成交價；若不乘1000，算出來的「均價」會
離譜地偏高1000倍。見 _fetch_after_hours_fixed_price_data() 的換算。
"""

import requests

from utils.data.exchange_common import ROC_YEAR_OFFSET, ExchangeFetchError

TWSE_STOCK_DAY_URL = "https://www.twse.com.tw/exchangeReport/STOCK_DAY"
TWSE_AFTER_HOURS_FIXED_PRICE_URL = "https://www.twse.com.tw/exchangeReport/BFT41U"
TWSE_DAILY_CLOSE_ALL_URL = "https://www.twse.com.tw/exchangeReport/MI_INDEX"
REQUEST_TIMEOUT_SECONDS = 10
DAILY_CLOSE_TABLE_FIRST_FIELD = "證券代號"  # MI_INDEX 一次回傳十幾張表，個股收盤行情那張的第一欄
DAILY_CLOSE_CODE_COLUMN = 0
DAILY_CLOSE_PRICE_COLUMN = 8  # fields: 證券代號, 證券名稱, 成交股數, 成交筆數, 成交金額, 開盤價, 最高價, 最低價, 收盤價, ...
DAILY_QUOTE_COLUMNS = {"Open": 5, "High": 6, "Low": 7, "Close": 8}


def _get_json(url: str, params: dict) -> dict:
    """GET 一個 TWSE 端點；連線失敗或回傳不是 JSON 丟 ExchangeFetchError。

    payload 的 stat 不是 OK（休市、還沒公布、查無資料）屬於「沒資料」，交給呼叫端判斷。
    """

    try:
        response = requests.get(url, params=params, timeout=REQUEST_TIMEOUT_SECONDS)
        response.raise_for_status()
        return response.json()
    except (requests.RequestException, ValueError) as exc:
        raise ExchangeFetchError(f"TWSE {url} 查詢失敗（{params}）：{exc}") from exc


def _fetch_month_data(stock_code: str, date: str) -> list[list[str]]:
    """抓 date 那個月份、該股票每個交易日的原始資料（TWSE 這個端點一次回傳整個月）。"""

    payload = _get_json(TWSE_STOCK_DAY_URL, {"response": "json", "date": date.replace("-", ""), "stockNo": stock_code})
    if payload.get("stat") != "OK":
        return []
    return payload.get("data", [])


def _parse_roc_date(roc_date: str) -> str:
    """把 TWSE 用的民國日期（115/09/18）轉成西元格式（2026-09-18）。"""

    year, month, day = roc_date.split("/")
    return f"{int(year) + ROC_YEAR_OFFSET}-{month}-{day}"


def _fetch_after_hours_fixed_price_data(date: str) -> dict[str, tuple[float, float]]:
    """盤後定價交易是獨立報表（BFT41U），一次呼叫回傳當天全市場，不是像
    STOCK_DAY那樣要逐檔查。回傳 {股票代碼: (成交股數, 成交金額)}；當天沒有
    盤後定價交易成交的股票不會出現在這份資料裡（這是報表本身的行為，不是
    查詢錯誤），呼叫端用 .get(code, (0.0, 0.0)) 處理缺值。

    連線失敗丟 ExchangeFetchError：少了盤後定價的量，算出來的均價就不是官方均價。
    """

    payload = _get_json(TWSE_AFTER_HOURS_FIXED_PRICE_URL, {"response": "json", "date": date.replace("-", "")})
    if payload.get("stat") != "OK":
        return {}

    result: dict[str, tuple[float, float]] = {}
    for row in payload.get("data", []):
        try:
            code = row[0]
            lots = float(row[2].replace(",", ""))  # 單位是「張」，不是「股」（見模組說明的單位陷阱）
            amount = float(row[4].replace(",", ""))
        except (ValueError, IndexError):
            continue
        if lots > 0:
            result[code] = (lots * 1000, amount)  # 換算成股，才能跟STOCK_DAY的成交股數加總
    return result


def load_average_price(
    stock_code: str, date: str, after_hours_data: dict[str, tuple[float, float]] | None = None
) -> float | None:
    """算出一支股票在指定日期的當日成交均價 =
    (一般盤成交金額 + 盤後定價交易成交金額) / (一般盤成交股數 + 盤後定價交易成交股數)。

    官方規則明確要求均價要包含盤後定價交易（見模組說明的2026-10-08修正），
    零股、鉅額交易本來就不在STOCK_DAY跟BFT41U任何一份報表裡，不用額外處理。

    查不到一般盤資料（當天沒交易、股票代碼錯誤）回傳 None，呼叫端要自己決定
    fallback（見 market_data.py 用收盤價當備援）。任一端點連線失敗丟
    ExchangeFetchError。

    after_hours_data 是選填的 {代號: (股數, 金額)} 查詢表——批次呼叫
    load_average_prices() 時，當天的盤後定價交易只會對整個市場打一次
    BFT41U，不是每檔股票各打一次，這裡讓呼叫端把那份結果傳進來共用；單獨
    呼叫這個函式時沒有傳就自己再查一次。
    """

    rows = _fetch_month_data(stock_code, date)

    regular_shares = regular_amount = None
    for row in rows:
        try:
            if _parse_roc_date(row[0]) != date:
                continue
            regular_shares = float(row[1].replace(",", ""))
            regular_amount = float(row[2].replace(",", ""))
        except (ValueError, IndexError):
            continue
        break

    if regular_shares is None or regular_shares <= 0:
        return None

    if after_hours_data is None:
        after_hours_data = _fetch_after_hours_fixed_price_data(date)
    after_hours_shares, after_hours_amount = after_hours_data.get(stock_code, (0.0, 0.0))

    total_shares = regular_shares + after_hours_shares
    total_amount = regular_amount + after_hours_amount
    return round(total_amount / total_shares, 2)


def load_average_prices(stock_codes: list[str], date: str) -> dict[str, float]:
    """批次算出多支股票在指定日期的當日成交均價，查不到的股票直接不在回傳結果裡。

    盤後定價交易（BFT41U）對整個市場只打一次，不是每檔股票各打一次——跟
    STOCK_DAY逐檔查的設計不同，批次處理時要在迴圈外先抓好共用。
    """

    after_hours_data = _fetch_after_hours_fixed_price_data(date)

    prices: dict[str, float] = {}
    for code in stock_codes:
        price = load_average_price(code, date, after_hours_data=after_hours_data)
        if price is not None:
            prices[code] = price
    return prices


def load_daily_quotes(date: str) -> dict[str, dict[str, float]]:
    """指定交易日全部上市股票的官方開高低收，回傳 {代號: {"Open", "High", "Low", "Close"}}。

    給 utils/data/market_data.py 補 yfinance 缺的K棒用（2026-10-13 實測：yfinance 整個漏掉
    10/12，系統把 10/8 當成「前日」，委託股數用到舊價格）。當天無成交（「--」）的
    股票不放進結果；該日沒有資料回傳空字典，連線失敗丟 ExchangeFetchError。
    """

    payload = _get_json(TWSE_DAILY_CLOSE_ALL_URL, {"response": "json", "date": date.replace("-", ""), "type": "ALLBUT0999"})
    if payload.get("stat") != "OK":
        return {}

    daily_close_table = next(
        (
            table
            for table in payload.get("tables", [])
            if table.get("fields") and table["fields"][0] == DAILY_CLOSE_TABLE_FIRST_FIELD
        ),
        None,
    )
    if daily_close_table is None:
        return {}

    quotes: dict[str, dict[str, float]] = {}
    for row in daily_close_table.get("data", []):
        try:
            quotes[row[DAILY_CLOSE_CODE_COLUMN]] = {
                field: float(row[column].replace(",", "")) for field, column in DAILY_QUOTE_COLUMNS.items()
            }
        except (ValueError, IndexError, AttributeError):
            continue  # 「--」＝當天無成交
    return quotes


def load_closing_prices(date: str) -> dict[str, float]:
    """指定交易日全部上市股票的官方收盤價，回傳 {代號: 收盤價}。

    D-Plan 委託股數的官方公式用「交易所公布的前日收盤價」（主辦方 C2 用它重算），
    所以這個價格不能用 yfinance 代替——2026-10-12 用 9/1~10/8 真實資料比對過，
    yfinance 在除權息／股票分割前後會回溯調整（2890 永豐金連續 6 天低 0.33 元、
    6669 緯穎分割前一天差 5,185 元），即使 auto_adjust=False 也一樣。

    用 MI_INDEX（每日收盤行情）一次查全市場，不是 STOCK_DAY 逐檔逐月查。
    當天沒有成交的股票收盤價欄位是「--」，不放進結果；該日沒有資料（休市、
    還沒公布）回傳空字典，連線失敗丟 ExchangeFetchError，呼叫端自行決定 fallback。
    """

    return {code: quote["Close"] for code, quote in load_daily_quotes(date).items()}
