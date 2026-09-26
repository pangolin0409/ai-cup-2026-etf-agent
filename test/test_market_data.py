"""utils/market_data.py 的 _resolve_ticker_symbol()：上市/上櫃 yfinance 後綴判斷，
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

from utils.market_data import MarketDataLoader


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
