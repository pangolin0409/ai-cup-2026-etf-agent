"""
第一層篩選 - 資料源

對應 my_doc/stock_selection_strategy.md 第一層需要的六項資料。這個模組故意
不重用 utils/market_data.py／utils/twse_data.py（那兩個是給每日 pipeline 用
的，只處理上市股 .TW；這裡要跑官方150檔全部，含48檔上櫃 .TWO，職責不同，
獨立一份，見開發計畫說明）。

抓資料前實際打過官方 API 驗證過欄位長什麼樣子，不是照文件猜的：

- 月營收（含YoY%，TWSE/TPEx 已經幫你算好，不用自己算）：
    TWSE https://openapi.twse.com.tw/v1/opendata/t187ap05_L（上市，1086家）
    TPEx https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O（上櫃，892家）
  兩邊回傳格式一樣（中文欄位名），都是「目前最新一期」的全市場快照，一次
  打完就有所有公司，不用逐檔查。注意 TWSE 這裡一定要用 "_L"（上市）後綴，
  一開始誤用了 "_P" 這個變體，實測發現裡面連台積電都沒有、只有301筆（可能
  是興櫃或其他子集），覆蓋率不可信；"_L" 有1086筆且台積電確實在裡面，才是
  對的端點。

- EPS（近4季、連續虧損季數判斷）：改用 yfinance 的
  Ticker(...).quarterly_income_stmt 裡的 "Diluted EPS"，不是官方 TWSE
  OpenAPI 的綜合損益表端點（/opendata/t187ap06_X_ci）——那個端點實測後發現
  只有「最新一期」快照、沒有歷史深度，連 2330 都不在資料裡，撐不起「近4季」
  這個需求。yfinance 這裡給的是已經拆算好的單季數字（不是台股財報公告的
  累計數），不用自己做累計差分，反而更簡單可靠。

- 融資餘額：
    TWSE（舊版查詢）https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN
    TPEx https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance
  兩邊回傳的「餘額」單位都是「張」（1000股），不是股數或金額，算融資餘額/
  市值比之前要先 ×1000×股價 换成金額。TPEx 這支 API 用 gzip 傳輸有時候會
  斷線（IncompleteRead），要帶 Accept-Encoding: identity 關掉壓縮才穩定。

- 日成交量／近10日收盤價（判斷跌停用）：yfinance 的 Ticker(...).history()。
  原本規劃 TWSE 用舊版 STOCK_DAY、TPEx 逐日打全市場快照湊出10天歷史，後來
  實測發現 TPEx 那支快照 API 不接受歷史日期查詢、永遠只給「今天」，撐不起
  「近10個交易日」的需求，改成兩邊統一用 yfinance（反正 EPS／市值已經在用
  了），不用維護兩套不對稱的抓法。

- 市值：yfinance 的 fast_info.market_cap（官方 API 找不到直接端點，見開發
  計畫說明；已實測 2330.TW／5274.TWO 都能正確回傳）。

有本地檔案快取（stock_selection/output/raw_cache/），同一支股票不會重複打
API——150檔 × 好幾種資料源，網路來回次數不少，開發時重跑不用每次都等。
"""

import csv
import json
import time
from datetime import date as date_cls, timedelta
from pathlib import Path

import requests
import yfinance as yf

STOCK_SELECTION_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = STOCK_SELECTION_DIR.parent
STOCK_LIST_PATH = PROJECT_ROOT / "official_doc" / "stock_150_list.csv"
CACHE_DIR = STOCK_SELECTION_DIR / "output" / "raw_cache"

MARKET_TYPE_TWSE = "上市"
MARKET_TYPE_TPEX = "上櫃"

REQUEST_TIMEOUT_SECONDS = 30
REQUEST_PACING_SECONDS = 0.3  # 禮貌性間隔，不要連續轟炸官方 API

TWSE_MONTHLY_REVENUE_URL = "https://openapi.twse.com.tw/v1/opendata/t187ap05_L"
TPEX_MONTHLY_REVENUE_URL = "https://www.tpex.org.tw/openapi/v1/mopsfin_t187ap05_O"
TWSE_MARGIN_BALANCE_URL = "https://www.twse.com.tw/rwd/zh/marginTrading/MI_MARGN"
TPEX_MARGIN_BALANCE_URL = "https://www.tpex.org.tw/openapi/v1/tpex_mainboard_margin_balance"

# TPEx 的 API 用 gzip 傳輸偶爾會斷線，關掉壓縮換穩定（實測發現的，不是預防性寫法）。
NO_COMPRESSION_HEADERS = {"Accept-Encoding": "identity"}

LOOKBACK_TRADING_DAYS = 10  # 「最近10日無跌停」用


class DataSourceError(Exception):
    """打官方 API 失敗、或回傳格式跟預期不符時拋出。"""


# ---------------------------------------------------------------------------
# 股票名單
# ---------------------------------------------------------------------------


def load_stock_universe() -> list[dict]:
    """讀官方150檔名單，回傳 [{"code","name","market_type","sector_main","sector_sub"}, ...]。"""

    with open(STOCK_LIST_PATH, encoding="utf-8-sig") as f:
        reader = csv.DictReader(f)
        universe = []
        for row in reader:
            code = row.get("stock_code", "").strip()
            if not code:
                continue
            universe.append(
                {
                    "code": code,
                    "name": row["stock_name"].strip(),
                    "market_type": row["market_type"].strip(),
                    "sector_main": row.get("sector_main", "").strip(),
                    "sector_sub": row.get("sector_sub", "").strip(),
                }
            )
        return universe


def yfinance_ticker_symbol(code: str, market_type: str) -> str:
    """上市加 .TW、上櫃加 .TWO（yfinance 慣例）。"""

    suffix = ".TW" if market_type == MARKET_TYPE_TWSE else ".TWO"
    return f"{code}{suffix}"


# ---------------------------------------------------------------------------
# 快取
# ---------------------------------------------------------------------------


def _cache_path(key: str) -> Path:
    return CACHE_DIR / f"{key}.json"


def _read_cache(key: str):
    path = _cache_path(key)
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError:
        return None


def _write_cache(key: str, data) -> None:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    _cache_path(key).write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")


# ---------------------------------------------------------------------------
# 月營收（含 YoY%）
# ---------------------------------------------------------------------------


def _parse_monthly_revenue_rows(rows: list[dict]) -> dict[str, dict]:
    result = {}
    for row in rows:
        code = row.get("公司代號", "").strip()
        if not code:
            continue
        try:
            current_revenue = float(row["營業收入-當月營收"])
            yoy_pct = float(row["營業收入-去年同月增減(%)"])
        except (KeyError, ValueError):
            continue  # 個別公司資料缺漏或格式異常，跳過不中斷整批
        try:
            # 景氣循環股（水泥/鋼鐵/塑化/航運等）單月營收波動大，Layer 1 判斷改用
            # 累計營收YoY 比較穩定，見 layer1_filter.py 的 REVENUE_YOY_CUMULATIVE_SECTORS。
            cumulative_yoy_pct = float(row["累計營業收入-前期比較增減(%)"])
        except (KeyError, ValueError):
            cumulative_yoy_pct = None
        result[code] = {
            "data_month": row.get("資料年月", ""),
            "current_revenue": current_revenue,
            "yoy_pct": yoy_pct,
            "cumulative_yoy_pct": cumulative_yoy_pct,
        }
    return result


def fetch_all_monthly_revenue() -> dict[str, dict]:
    """一次打 TWSE + TPEx 的月營收快照（全市場），回傳 {code: {data_month, current_revenue, yoy_pct}}。"""

    cached = _read_cache("monthly_revenue")
    if cached is not None:
        return cached

    combined = {}
    for name, url in [("TWSE", TWSE_MONTHLY_REVENUE_URL), ("TPEx", TPEX_MONTHLY_REVENUE_URL)]:
        response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers=NO_COMPRESSION_HEADERS)
        response.raise_for_status()
        combined.update(_parse_monthly_revenue_rows(response.json()))
        time.sleep(REQUEST_PACING_SECONDS)

    _write_cache("monthly_revenue", combined)
    return combined


# ---------------------------------------------------------------------------
# 融資餘額（單位：張，1張=1000股）
# ---------------------------------------------------------------------------


def _fetch_twse_margin_balance(date_str: str) -> dict[str, float]:
    """date_str 格式 YYYYMMDD。回傳 {code: 今日融資餘額(張)}。"""

    try:
        response = requests.get(
            TWSE_MARGIN_BALANCE_URL,
            params={"response": "json", "date": date_str, "selectType": "ALL"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=NO_COMPRESSION_HEADERS,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        # 見 _fetch_twse_institutional_flow_for_date() 同樣的防呆說明。
        return {}
    if payload.get("stat") != "OK":
        return {}

    # 第二個表格「融資融券彙總(全部)」的欄位（實測過，順序固定）：
    # ['代號','名稱','買進','賣出','現金償還','前日餘額','今日餘額'(融資),
    #  '次一營業日限額','買進','賣出','現券償還','前日餘額','今日餘額'(融券),
    #  '次一營業日限額','資券互抵','註記']
    # 「今日餘額」這個欄位名重複出現兩次（融資一次、融券一次），不能用欄位名
    # 動態找，只能用固定位置：index 0 = 代號、index 6 = 融資今日餘額。
    CODE_COLUMN_INDEX = 0
    MARGIN_BALANCE_COLUMN_INDEX = 6

    for table in payload.get("tables", []):
        fields = table.get("fields", [])
        if len(fields) < 16 or fields[0] != "代號":
            continue  # 不是我們要的那個表格（另一個是全市場加總，只有6欄）
        result = {}
        for data_row in table.get("data", []):
            code = data_row[CODE_COLUMN_INDEX].strip()
            try:
                result[code] = float(data_row[MARGIN_BALANCE_COLUMN_INDEX].replace(",", ""))
            except (ValueError, IndexError):
                continue
        return result
    return {}


def _fetch_tpex_margin_balance() -> dict[str, float]:
    """回傳 {code: 今日融資餘額(張)}（TPEx 這支 API 只給最新一天，沒有 date 參數）。"""

    response = requests.get(TPEX_MARGIN_BALANCE_URL, timeout=REQUEST_TIMEOUT_SECONDS, headers=NO_COMPRESSION_HEADERS)
    response.raise_for_status()
    result = {}
    for row in response.json():
        code = row.get("SecuritiesCompanyCode", "").strip()
        if not code:
            continue
        try:
            result[code] = float(row["MarginPurchaseBalance"])
        except (KeyError, ValueError):
            continue
    return result


MARGIN_BALANCE_LOOKBACK_DAYS = 5  # 查不到「今天」的融資餘額（收盤後才公告）時，往前找幾天


def fetch_all_margin_balance() -> dict[str, float]:
    """回傳 {code: 今日融資餘額(張)}。

    TWSE 這支查詢當天資料要收盤後才有（盤中查「今天」會回傳查無資料），往前
    找到最近一個有資料的交易日為止；TPEx 那支固定回傳「最新一天」，沒有這個
    問題。
    """

    cached = _read_cache("margin_balance")
    if cached is not None:
        return cached

    combined: dict[str, float] = {}
    for days_back in range(MARGIN_BALANCE_LOOKBACK_DAYS):
        query_date = (date_cls.today() - timedelta(days=days_back)).strftime("%Y%m%d")
        combined = dict(_fetch_twse_margin_balance(query_date))
        time.sleep(REQUEST_PACING_SECONDS)
        if combined:
            break
    combined.update(_fetch_tpex_margin_balance())

    _write_cache("margin_balance", combined)
    return combined


def fetch_twse_margin_balance_as_of(as_of_date: str, lookback_days: int = MARGIN_BALANCE_LOOKBACK_DAYS) -> dict[str, float]:
    """回傳 {code: 融資餘額(張)}，往回找 as_of_date（含）以前最近一個有資料的
    交易日——只有TWSE（上市），供回測用（見 stock_selection/layer1_backtest.py）。

    TPEx（上櫃）的融資餘額API沒有date參數、永遠只給「今天」，回測時上櫃股這項
    只能算資料不足，是資料源本身的限制，跟法人籌碼因子同一種缺口（見
    fetch_institutional_flow() 的說明），不在這個函數的範圍內處理。
    """

    cache_key = f"margin_balance_twse_as_of_{as_of_date}"
    cached = _read_cache(cache_key)
    if cached is not None:
        return cached

    anchor = date_cls.fromisoformat(as_of_date)
    combined: dict[str, float] = {}
    for days_back in range(lookback_days):
        query_date = (anchor - timedelta(days=days_back)).strftime("%Y%m%d")
        combined = dict(_fetch_twse_margin_balance(query_date))
        time.sleep(REQUEST_PACING_SECONDS)
        if combined:
            break

    _write_cache(cache_key, combined)
    return combined


# ---------------------------------------------------------------------------
# 近10個交易日收盤價與成交量（判斷跌停、日成交量門檻用）
# ---------------------------------------------------------------------------
# 原本想 TWSE 用舊版 STOCK_DAY（單檔單月）、TPEx 用全市場快照逐日打，後來
# 發現 TPEx 那支快照 API 不接受歷史日期查詢，永遠只給「今天」，撐不起「近10
# 個交易日」的需求。改成兩邊統一用 yfinance 的 .history()——反正 EPS／市值
# 已經在用 yfinance 了，這裡跟著統一，不用維護兩套不對稱的抓法，也不用煩惱
# TPEx 缺歷史端點的問題。


def fetch_daily_history(code: str, market_type: str) -> list[dict]:
    """單一股票近 LOOKBACK_TRADING_DAYS 個交易日的 {"shares_traded","close"}，舊到新排序。"""

    cached = _read_cache(f"daily_history_{code}")
    if cached is not None:
        return cached

    symbol = yfinance_ticker_symbol(code, market_type)
    history = yf.Ticker(symbol).history(period="2mo", auto_adjust=True)
    history = history.dropna(subset=["Close", "Volume"])

    rows = [
        {"shares_traded": float(row.Volume), "close": float(row.Close)}
        for row in history.itertuples()
    ][-LOOKBACK_TRADING_DAYS:]

    _write_cache(f"daily_history_{code}", rows)
    return rows


# ---------------------------------------------------------------------------
# EPS（近4季，逐季非累計數）與市值：yfinance
# ---------------------------------------------------------------------------


EARNINGS_HISTORY_LOOKBACK_QUARTERS = 8  # 抓夠深，近4季累計跟連續虧損季數判斷都要用


def fetch_fundamentals_yfinance(code: str, market_type: str) -> dict:
    """回傳 {"market_cap": float|None, "quarterly_eps": [float, ...]}（最新在前）。

    quarterly_eps 原本想用 ticker.quarterly_income_stmt 的 "Diluted EPS"，實測
    發現這個經常缺最舊一季的資料（例如 2330 抓4季只有3季有值），撐不起「近4季
    累計」的需求。改用 ticker.get_earnings_dates()：這支給的「Reported EPS」
    是已公告的單季數字（一樣不是累計數），實測 2330（大型股）跟 3491（小型股）
    都能拿到 6 季以上連續無缺漏的資料，比 quarterly_income_stmt 可靠。只保留
    「已公告」的季度（未來的財報公告日期 Reported EPS 會是 NaN，代表還沒發生，
    這裡直接濾掉，不當成缺值）。
    """

    cached = _read_cache(f"fundamentals_{code}")
    if cached is not None:
        return cached

    symbol = yfinance_ticker_symbol(code, market_type)
    ticker = yf.Ticker(symbol)

    try:
        market_cap = float(ticker.fast_info.market_cap)
    except Exception:  # noqa: BLE001 - 個股資料抓不到時要能跳過，不能讓整批中斷
        market_cap = None

    quarterly_eps: list[float] = []
    try:
        earnings = ticker.get_earnings_dates(limit=EARNINGS_HISTORY_LOOKBACK_QUARTERS)
        if earnings is not None and "Reported EPS" in earnings.columns:
            quarterly_eps = [float(v) for v in earnings["Reported EPS"].dropna().tolist()]
    except Exception:  # noqa: BLE001
        pass

    result = {"market_cap": market_cap, "quarterly_eps": quarterly_eps}
    _write_cache(f"fundamentals_{code}", result)
    return result


EARNINGS_HISTORY_LOOKBACK_QUARTERS_FOR_BACKTEST = 16  # 回測用，抓夠深才能在任意歷史T之前還湊得到4季


def fetch_quarterly_eps_as_of(code: str, market_type: str, as_of_date: str, quarters: int = 4) -> list[float]:
    """回傳「T當下已公告」的近quarters季EPS（最新在前），供 Layer1 歷史回測用。

    ticker.get_earnings_dates() 的index本身就是「財報公告日」，這裡直接篩選
    公告日<=T的那些，不是用「財報所屬季度」去猜——避免用到T當下還沒公告的
    數字（財報公告本身就有落後於季度結束日1.5~3個月的時間差，見
    layer1_backtest.py 的說明）。
    """

    cache_key = f"eps_history_{code}"
    cached = _read_cache(cache_key)
    if cached is None:
        symbol = yfinance_ticker_symbol(code, market_type)
        try:
            earnings = yf.Ticker(symbol).get_earnings_dates(limit=EARNINGS_HISTORY_LOOKBACK_QUARTERS_FOR_BACKTEST)
            if earnings is not None and "Reported EPS" in earnings.columns:
                earnings = earnings.dropna(subset=["Reported EPS"])
                cached = [
                    {"date": idx.date().isoformat(), "eps": float(row["Reported EPS"])}
                    for idx, row in earnings.iterrows()
                ]
            else:
                cached = []
        except Exception:  # noqa: BLE001
            cached = []
        _write_cache(cache_key, cached)

    target_date = date_cls.fromisoformat(as_of_date)
    published_by_t = [row for row in cached if date_cls.fromisoformat(row["date"]) <= target_date]
    return [row["eps"] for row in published_by_t[:quarters]]


def approximate_market_cap_as_of(code: str, market_type: str, close_price_as_of: float | None) -> float | None:
    """市值沒有直接的歷史查詢端點，用「現在的股數 x 當時收盤價」近似——股數
    變動（增資/減資/庫藏股）相對緩慢，短期近似誤差可以接受，見對話紀錄的
    可行性確認。"""

    if close_price_as_of is None:
        return None
    cache_key = f"shares_outstanding_{code}"
    shares = _read_cache(cache_key)
    if shares is None:
        symbol = yfinance_ticker_symbol(code, market_type)
        try:
            shares = float(yf.Ticker(symbol).fast_info.get("shares"))
        except Exception:  # noqa: BLE001
            shares = None
        _write_cache(cache_key, shares)
    if not shares:
        return None
    return shares * close_price_as_of


# ---------------------------------------------------------------------------
# 第二層專用：延長價格歷史（60MA、20天報酬、5日均量比要用）
# ---------------------------------------------------------------------------

LAYER2_PRICE_HISTORY_LOOKBACK_DAYS = 65  # 60MA要60天+緩衝


def fetch_price_history_extended(code: str, market_type: str) -> list[dict]:
    """單一股票近 LAYER2_PRICE_HISTORY_LOOKBACK_DAYS 個交易日的
    {"shares_traded","close"}，舊到新排序。跟第一層的 fetch_daily_history()
    是同一種資料、同一個抓法（yfinance .history()），只是要的天數長很多（60MA
    要60天歷史），故意用不同的快取key，不跟第一層互相覆蓋。
    """

    cached = _read_cache(f"price_history_ext_{code}")
    if cached is not None:
        return cached

    symbol = yfinance_ticker_symbol(code, market_type)
    history = yf.Ticker(symbol).history(period="4mo", auto_adjust=True)
    history = history.dropna(subset=["Close", "Volume"])

    rows = [
        {"shares_traded": float(row.Volume), "close": float(row.Close)}
        for row in history.itertuples()
    ][-LAYER2_PRICE_HISTORY_LOOKBACK_DAYS:]

    _write_cache(f"price_history_ext_{code}", rows)
    return rows


# ---------------------------------------------------------------------------
# 第二層專用：三大法人買賣超（近5個交易日）
# ---------------------------------------------------------------------------
# TWSE 的 T86 支援 date 參數可以回溯查詢，一次打齊近5個交易日；TPEx 的
# tpex_3insti_daily_trading 跟 Layer1 踩過的 tpex_mainboard_daily_close_quotes
# 一樣，不接受歷史日期查詢、永遠只給「今天」。上市股用 TWSE 沒問題，上櫃股
# 只能每天實際執行一次，把當天快照存成帶日期戳記的檔案，累積到第5個交易日
# 才有完整近5日資料——第一次執行天數不夠，是資料源限制，不是bug。

TWSE_INSTITUTIONAL_FLOW_URL = "https://www.twse.com.tw/rwd/zh/fund/T86"
TPEX_INSTITUTIONAL_FLOW_URL = "https://www.tpex.org.tw/openapi/v1/tpex_3insti_daily_trading"

INSTITUTIONAL_FLOW_LOOKBACK_DAYS = 5


def _fetch_twse_institutional_flow_for_date(date_str: str) -> dict[str, dict]:
    """單一交易日，TWSE全市場的三大法人買賣超，回傳
    {code: {"trust_net_buy_shares","foreign_net_buy_shares"}}。非交易日/查無
    資料回傳空字典（呼叫端會自動跳過，往前找下一天）。

    「外資」取「外陸資買賣超股數(不含外資自營商)」這條，是台股媒體最常引用的
    「外資買賣超」headline數字，沒有疊加「外資自營商」那個較小的子分類。
    """

    try:
        response = requests.get(
            TWSE_INSTITUTIONAL_FLOW_URL,
            params={"response": "json", "date": date_str, "selectType": "ALL"},
            timeout=REQUEST_TIMEOUT_SECONDS,
            headers=NO_COMPRESSION_HEADERS,
        )
        response.raise_for_status()
        payload = response.json()
    except (requests.RequestException, ValueError):
        # 偶發的暫時性網路問題／TWSE回傳非JSON內容（例如維護中的錯誤頁面），
        # 不該讓整個回測/每日流程掛掉——回傳空字典，呼叫端本來就會自動往前
        # 找下一天湊齊天數，跟「非交易日」的處理方式一致。
        return {}
    if payload.get("stat") != "OK":
        return {}

    fields = payload.get("fields", [])
    try:
        code_idx = fields.index("證券代號")
        trust_idx = fields.index("投信買賣超股數")
        foreign_idx = fields.index("外陸資買賣超股數(不含外資自營商)")
    except ValueError:
        return {}

    result = {}
    for row in payload.get("data", []):
        code = row[code_idx].strip()
        try:
            result[code] = {
                "trust_net_buy_shares": float(row[trust_idx].replace(",", "")),
                "foreign_net_buy_shares": float(row[foreign_idx].replace(",", "")),
            }
        except (ValueError, IndexError):
            continue
    return result


def fetch_all_institutional_flow_twse(
    trading_days: int = INSTITUTIONAL_FLOW_LOOKBACK_DAYS, as_of_date: str | None = None
) -> dict[str, dict]:
    """回傳 {日期YYYYMMDD: {code: {...}}}，近 trading_days 個「有資料」的交易日
    （遇到假日/尚未公告的日期會跳過，往前多找幾天湊齊）。一次打完存快取，不會
    每支股票各打一次（150檔共用同一份，跟第一層的月營收/融資餘額同一個模式）。

    as_of_date（YYYY-MM-DD，選填）：往前找的錨點日期，預設 today()（每日流程
    正常用法）。回測（見 stock_selection/layer2_backtest.py）需要「只用歷史
    某天以前的資料」，不能用 today() 當錨點，所以開放外部指定——T86本身就支援
    指定日期查詢，只是這裡原本寫死錨點是今天，不是資料源限制。
    """

    anchor = date_cls.fromisoformat(as_of_date) if as_of_date else date_cls.today()
    cache_key = "institutional_flow_twse" if as_of_date is None else f"institutional_flow_twse_as_of_{as_of_date}"
    cached = _read_cache(cache_key)
    if cached is not None:
        return cached

    result: dict[str, dict] = {}
    calendar_days_checked = 0
    max_calendar_days_to_check = trading_days * 3  # 遇到假日會跳過，多留一點餘裕
    while len(result) < trading_days and calendar_days_checked < max_calendar_days_to_check:
        query_date = (anchor - timedelta(days=calendar_days_checked)).strftime("%Y%m%d")
        calendar_days_checked += 1
        day_data = _fetch_twse_institutional_flow_for_date(query_date)
        if day_data:
            result[query_date] = day_data
        time.sleep(REQUEST_PACING_SECONDS)

    _write_cache(cache_key, result)
    return result


def fetch_all_institutional_flow_tpex_today() -> dict[str, dict]:
    """今天的TPEx三大法人快照（全市場），同時存一份帶日期戳記的檔案供日後累積
    （檔名 institutional_flow_tpex_{YYYYMMDD}.json，不會被同一天重跑覆蓋掉
    內容，但也不會一天存兩筆）。
    """

    today_str = date_cls.today().strftime("%Y%m%d")
    dated_cache_key = f"institutional_flow_tpex_{today_str}"
    cached = _read_cache(dated_cache_key)
    if cached is not None:
        return cached

    response = requests.get(
        TPEX_INSTITUTIONAL_FLOW_URL, timeout=REQUEST_TIMEOUT_SECONDS, headers=NO_COMPRESSION_HEADERS
    )
    response.raise_for_status()
    result = {}
    for row in response.json():
        code = row.get("SecuritiesCompanyCode", "").strip()
        if not code:
            continue
        try:
            # 自己用 買進-賣出 算買賣超，不直接讀 API 裡叫 "...-Difference" 的
            # 欄位——實測發現這支API的「Difference」欄位名字拼法很不穩定（例如
            # 外資那條實際欄位名中間多一個空格
            # "ForeignInvestorsInclude MainlandAreaInvestors-Difference"，
            # 跟同一筆資料裡 TotalBuy/TotalSell 欄位的拼法不一致），用買賣量自己
            # 算，不依賴那個容易拼錯/看漏的欄位名。
            trust_net_buy_shares = float(row["SecuritiesInvestmentTrustCompanies-TotalBuy"]) - float(
                row["SecuritiesInvestmentTrustCompanies-TotalSell"]
            )
            foreign_net_buy_shares = float(row["ForeignInvestorsIncludeMainlandAreaInvestors-TotalBuy"]) - float(
                row["ForeignInvestorsIncludeMainlandAreaInvestors-TotalSell"]
            )
            result[code] = {
                "trust_net_buy_shares": trust_net_buy_shares,
                "foreign_net_buy_shares": foreign_net_buy_shares,
            }
        except (KeyError, ValueError):
            continue

    _write_cache(dated_cache_key, result)
    return result


def _get_institutional_flow_series_tpex(code: str) -> list[dict]:
    """把累積的每日TPEx快照檔案湊成這支股票的近5日序列（由舊到新），可能不足
    5天——第一次執行只會有今天一筆，要連續實際執行超過5個交易日才會湊齊。
    """

    fetch_all_institutional_flow_tpex_today()  # 確保今天有存一份
    series = []
    for snapshot_file in sorted(CACHE_DIR.glob("institutional_flow_tpex_*.json")):
        day_data = json.loads(snapshot_file.read_text(encoding="utf-8"))
        if code in day_data:
            series.append(day_data[code])
    return series[-INSTITUTIONAL_FLOW_LOOKBACK_DAYS:]


def fetch_institutional_flow(
    code: str, market_type: str, daily_volumes_5d: list[float] | None, as_of_date: str | None = None
) -> dict:
    """回傳 {"trust_buy_days_5d": int|None, "trust_net_buy_shares_5d": float|None,
    "foreign_trust_net_buy_ratio": float|None}，天數不足5天一律回傳 None（由
    layer2_filter.py 的 score_institutional_factor() 判定資料不足、算0分）。

    「外資+投信買超佔成交量比重」是近5個交易日的**累計**版本（跟「投信連買
    天數」同一個時間尺度，不是只看最新一天）：(近5日外資淨買超總股數 + 近5日
    投信淨買超總股數) ÷ 近5日總成交量。daily_volumes_5d 要傳跟法人資料同一段
    近5個交易日的每日成交量（呼叫端從 daily_history 的最後5筆按順序取），只
    取尾端5筆做加總，長度只要 >=5 筆就好，不用跟法人資料的日期逐筆對齊。

    as_of_date（選填）：見 fetch_all_institutional_flow_twse() 的說明，回測用。
    上櫃股沒有這個選項（TPEx沒有歷史查詢，見 _get_institutional_flow_series_tpex()），
    傳了也不會生效，一律回傳資料不足。
    """

    if market_type == MARKET_TYPE_TWSE:
        flow_by_date = fetch_all_institutional_flow_twse(as_of_date=as_of_date)
        sorted_dates = sorted(flow_by_date.keys())
        series = [flow_by_date[d][code] for d in sorted_dates if code in flow_by_date[d]]
    else:
        series = _get_institutional_flow_series_tpex(code)

    if len(series) < INSTITUTIONAL_FLOW_LOOKBACK_DAYS:
        return {"trust_buy_days_5d": None, "trust_net_buy_shares_5d": None, "foreign_trust_net_buy_ratio": None}

    recent = series[-INSTITUTIONAL_FLOW_LOOKBACK_DAYS:]
    trust_buy_days_5d = sum(1 for day in recent if day["trust_net_buy_shares"] > 0)
    trust_net_buy_shares_5d = sum(day["trust_net_buy_shares"] for day in recent)
    foreign_net_buy_shares_5d = sum(day["foreign_net_buy_shares"] for day in recent)

    if daily_volumes_5d and len(daily_volumes_5d) >= INSTITUTIONAL_FLOW_LOOKBACK_DAYS:
        total_volume_5d = sum(daily_volumes_5d[-INSTITUTIONAL_FLOW_LOOKBACK_DAYS:])
        foreign_trust_net_buy_ratio = (
            (trust_net_buy_shares_5d + foreign_net_buy_shares_5d) / total_volume_5d if total_volume_5d else None
        )
    else:
        foreign_trust_net_buy_ratio = None

    return {
        "trust_buy_days_5d": trust_buy_days_5d,
        "trust_net_buy_shares_5d": trust_net_buy_shares_5d,
        "foreign_trust_net_buy_ratio": foreign_trust_net_buy_ratio,
    }


# ---------------------------------------------------------------------------
# 第二層專用：上月營收YoY（MOPS歷史封存）
# ---------------------------------------------------------------------------
# 官方JSON快照API（t187ap05_L等）不管怎麼帶參數都只給「當月」，查不到歷史
# （實測過，見模組文件開頭）。改用MOPS舊版歷史月報封存，網址依年月固定、
# Big5編碼HTML、一個月份分產業別存成幾十張表，要用 pandas.read_html 解析再
# 合併——這條路已經實測過115年7月的資料抓得到、格式正確。

MOPS_MONTHLY_REVENUE_ARCHIVE_URL = "https://mopsov.twse.com.tw/nas/t21/{market}/t21sc03_{year}_{month}_0.html"


def fetch_monthly_revenue_for_period(year_roc: int, month: int, market_type: str) -> dict[str, dict]:
    """解析MOPS歷史月報封存，回傳
    {code: {"current_revenue": float, "yoy_pct": float, "cumulative_yoy_pct": float|None}}。

    cumulative_yoy_pct（累計營收YoY）是 Layer1 景氣循環股用的替代指標（見
    layer1_filter.py 的 REVENUE_YOY_CUMULATIVE_SECTORS），2026-09-27 實測確認
    歷史封存的表格裡確實有這個欄位（"累計營業收入前期比較 增減(%)"），可以
    正常回溯到任意歷史年月，不是只有即時快照API才有。
    """

    market_path = "sii" if market_type == MARKET_TYPE_TWSE else "otc"
    cache_key = f"mops_revenue_{market_path}_{year_roc}_{month}"
    cached = _read_cache(cache_key)
    if cached is not None:
        return cached

    import io

    import pandas as pd

    url = MOPS_MONTHLY_REVENUE_ARCHIVE_URL.format(market=market_path, year=year_roc, month=month)
    response = requests.get(url, timeout=REQUEST_TIMEOUT_SECONDS, headers=NO_COMPRESSION_HEADERS)
    response.raise_for_status()
    response.encoding = "big5"
    tables = pd.read_html(io.StringIO(response.text))

    result: dict[str, dict] = {}
    for table in tables:
        table.columns = [
            "".join(str(part) for part in col if "Unnamed" not in str(part)) if isinstance(col, tuple) else str(col)
            for col in table.columns
        ]
        code_col = next((c for c in table.columns if "代號" in c), None)
        yoy_col = next((c for c in table.columns if "去年同月" in c and "增減" in c), None)
        revenue_col = next((c for c in table.columns if c.endswith("當月營收")), None)
        cumulative_yoy_col = next((c for c in table.columns if "累計" in c and "增減" in c), None)
        if code_col is None or yoy_col is None:
            continue
        for _, row in table.iterrows():
            code = str(row[code_col]).strip()
            if not code or not code[0].isdigit():
                continue
            try:
                yoy_pct = float(row[yoy_col])
            except (ValueError, TypeError):
                continue
            try:
                current_revenue = float(row[revenue_col]) if revenue_col else None
            except (ValueError, TypeError):
                current_revenue = None
            try:
                cumulative_yoy_pct = float(row[cumulative_yoy_col]) if cumulative_yoy_col else None
            except (ValueError, TypeError):
                cumulative_yoy_pct = None
            result[code] = {
                "current_revenue": current_revenue,
                "yoy_pct": yoy_pct,
                "cumulative_yoy_pct": cumulative_yoy_pct,
            }

    _write_cache(cache_key, result)
    return result
