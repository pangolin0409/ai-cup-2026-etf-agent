"""utils/data/market_data.py 的 _resolve_ticker_symbol()：上市/上櫃 yfinance 後綴判斷，
以及 _calculate_indicators() 的 close/order_sizing_close 日期切分邏輯。

2026-09-24 修正：原本所有股票不分上市/上櫃都硬加 ".TW"，導致上櫃股（例如
5274信驊、6510精測）在 yfinance 查不到任何歷史資料，被系統誤判成「查無今日
市場數據」而遭排除。

2026-09-25 修正 lookahead bias：原本用 iloc[-1]/iloc[-2] 位置索引取「今天/前一日
收盤價」，代表哪一天完全取決於「執行當下 date 自己的K棒存不存在」——只有在
「date 已經收盤後才執行」（不管 date 是不是最新一天）這個特例下才剛好算對，如果
照規則在 date 開盤前執行（date 自己的資料還不存在），算出來的 order_sizing_close
會偷跑成更早一天的收盤價。這裡只測純函數，用合成資料，不連網路。
"""

import pandas as pd

from utils.data import market_data as market_data_module
from utils.data.exchange_common import ExchangeFetchError
from utils.data.market_data import MarketDataLoader


def _loader() -> MarketDataLoader:
    return MarketDataLoader()


def test_listed_stock_uses_tw_suffix():
    official_universe = {"2330": {"name": "台積電", "market_type": "上市"}}
    assert _loader()._resolve_ticker_symbol("2330", official_universe) == "2330.TW"


def test_otc_stock_uses_two_suffix():
    official_universe = {"3293": {"name": "鈊象", "market_type": "上櫃"}}
    assert _loader()._resolve_ticker_symbol("3293", official_universe) == "3293.TWO"


def test_unknown_code_defaults_to_listed_suffix_not_crash():
    """不在官方名單裡的代碼（理論上不該發生）保守當成上市股，不能直接噴例外。"""

    assert _loader()._resolve_ticker_symbol("9999", official_universe={}) == "9999.TW"


# --- 2026-09-25 之後：_calculate_indicators() 的 close / order_sizing_close ---


def _price_history(dates_and_closes: list[tuple[str, float]]) -> pd.DataFrame:
    """組一份最小可用的合成K線，Open/High/Low都跟Close同值（測試不關心這幾欄）。"""

    dates = pd.to_datetime([d for d, _ in dates_and_closes])
    closes = [c for _, c in dates_and_closes]
    return pd.DataFrame(
        {"Open": closes, "High": closes, "Low": closes, "Close": closes}, index=dates
    )


def test_calculate_indicators_when_date_own_bar_exists():
    """date當天的K棒已經存在（模擬「date收盤後才執行」）：close用date自己的、
    order_sizing_close用前一天的。"""

    price_history = _price_history(
        [("2026-10-26", 100.0), ("2026-10-27", 105.0), ("2026-10-28", 110.0)]
    )
    indicators = MarketDataLoader._calculate_indicators(price_history, "2026-10-28")
    assert indicators["close"] == 110.0
    assert indicators["order_sizing_close"] == 105.0


def test_calculate_indicators_when_date_own_bar_missing():
    """date當天的K棒還不存在（模擬「照規則在date開盤前執行」）：close退回最近已知的，
    order_sizing_close也是同一個值——不會因為多請求了date這天而偷跑到更早一天。"""

    price_history = _price_history([("2026-10-26", 100.0), ("2026-10-27", 105.0)])
    # 注意：這裡故意查詢一個資料裡完全沒有的未來日期(2026-10-28)，模擬「D-Plan
    # 寫的當下，date 自己還沒收盤，yfinance 根本抓不到」的真實情境。
    indicators = MarketDataLoader._calculate_indicators(price_history, "2026-10-28")
    assert indicators["close"] == 105.0
    assert indicators["order_sizing_close"] == 105.0


def test_calculate_indicators_order_sizing_close_never_uses_same_day_data():
    """回歸測試：就算 date 自己的K棒存在，order_sizing_close 也絕對不能等於它——
    這是這次修正要防的 lookahead bias 本體。"""

    price_history = _price_history(
        [("2026-10-26", 100.0), ("2026-10-27", 105.0), ("2026-10-28", 999.0)]
    )
    indicators = MarketDataLoader._calculate_indicators(price_history, "2026-10-28")
    assert indicators["order_sizing_close"] != 999.0
    assert indicators["order_sizing_close"] == 105.0


# --- 2026-10-13：yfinance 漏掉前一交易日時，用交易所開高低收補K棒 ---

QUOTE_1012 = {"Open": 39.5, "High": 40.3, "Low": 39.2, "Close": 40.15}


def test_missing_previous_day_bar_is_filled_from_exchange():
    """★ 真實案例：yfinance 從 10/8 直接跳到 10/13，寫 10/13 的 D-Plan 時前日要是 10/12（交易所
    40.15），不能是 10/8 的 39.1。"""

    history = _price_history([("2026-10-07", 39.9), ("2026-10-08", 39.1), ("2026-10-13", 38.55)])
    filled = MarketDataLoader._fill_missing_basis_bar(history, "2026-10-13", "2026-10-12", QUOTE_1012)

    indicators = MarketDataLoader._calculate_indicators(filled, "2026-10-13")
    assert indicators["order_sizing_close"] == 40.15
    assert indicators["order_sizing_date"] == "2026-10-12"


def test_missing_previous_day_bar_without_exchange_quote_returns_none():
    """補不到就回傳 None（呼叫端排除這檔），不能默默用更舊的價格。"""

    history = _price_history([("2026-10-08", 39.1)])
    assert MarketDataLoader._fill_missing_basis_bar(history, "2026-10-13", "2026-10-12", None) is None


def test_existing_previous_day_bar_is_left_untouched():
    history = _price_history([("2026-10-08", 39.1), ("2026-10-12", 40.15)])
    filled = MarketDataLoader._fill_missing_basis_bar(history, "2026-10-13", "2026-10-12", {"Open": 1, "High": 1, "Low": 1, "Close": 1})
    assert filled is history


def test_fill_keeps_timezone_aware_index():
    """yfinance 回傳的 index 帶 Asia/Taipei 時區，補上的K棒要同時區，不然排序／比較會出錯。"""

    history = _price_history([("2026-10-08", 39.1)])
    history.index = history.index.tz_localize("Asia/Taipei")
    filled = MarketDataLoader._fill_missing_basis_bar(history, "2026-10-13", "2026-10-12", QUOTE_1012)
    assert str(filled.index.tz) == "Asia/Taipei"
    assert list(filled.index.date.astype(str)) == ["2026-10-08", "2026-10-12"]


def test_indicator_history_takes_days_before_latest_and_skips_nan():
    """#6：indicator_history 取最新一天「之前」的 N 天，由舊到新；指標還是 NaN 的天跳過。

    手算：5 天資料、N=3 → 取第 2–4 天（不含第 5 天＝最新）；第 2 天 MA60 是 NaN → 只剩第 3、4 天。
    """

    nan = float("nan")
    history = MarketDataLoader._indicator_history(
        ma_short=pd.Series([1.0, 2.0, 3.0, 4.0, 5.0]),
        ma_long=pd.Series([nan, nan, 30.0, 40.0, 50.0]),
        k_line=pd.Series([10.0, 20.0, 30.0, 40.0, 50.0]),
        d_line=pd.Series([5.0, 15.0, 25.0, 35.0, 45.0]),
        bb_pct_b=pd.Series([0.1, 0.2, 0.3, 0.4, 0.5]),
        history_days=3,
    )
    assert history == [
        {"MA20": 3.0, "MA60": 30.0, "K": 30.0, "D": 25.0, "bb_pct_b": 0.3},
        {"MA20": 4.0, "MA60": 40.0, "K": 40.0, "D": 35.0, "bb_pct_b": 0.4},
    ]


def test_exchange_connection_failure_degrades_and_records_reason():
    """交易所連線失敗：照「查不到」的路徑降級（回空 dict），原因寫進 errors，不能默默吞掉（#32）。"""

    def fail(date):
        raise ExchangeFetchError("TPEx 連線逾時")

    errors: list[str] = []

    assert market_data_module._exchange_or_empty(errors, fail, "2026-10-08") == {}
    assert errors == ["TPEx 連線逾時"]
    assert market_data_module._exchange_or_empty(errors, lambda date: {"6446": 100.0}, "2026-10-08") == {"6446": 100.0}
    assert len(errors) == 1
