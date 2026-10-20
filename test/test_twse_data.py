"""utils/data/twse_data.py：純離線測試，requests.get一律monkeypatch掉，不連真的網路。"""

import pytest

import utils.data.twse_data as twse_mod
from utils.data.exchange_common import ExchangeFetchError


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


def _stock_day_payload(roc_date: str, shares: str, amount: str) -> dict:
    return {"stat": "OK", "data": [[roc_date, shares, amount, "", "", "", "", ""]]}


def _bft41u_payload(rows: list[tuple[str, str, str]]) -> dict:
    # 欄位順序對應真實API：代號,名稱,成交數量,成交筆數,成交金額,成交價,買量,賣量
    # 第三個參數(lots)單位是「張」(1張=1000股)，跟STOCK_DAY的「成交股數」單位不同
    return {
        "stat": "OK",
        "data": [[code, "名稱", lots, "1", amount, "0", "0", "0"] for code, lots, amount in rows],
    }


def test_load_average_price_includes_after_hours_fixed_price_volume(monkeypatch):
    """官方規則：均價要包含盤後定價交易——這是2026-10-08修正的核心行為。

    盤後定價交易回傳的成交數量單位是「張」，實測驗證過（535,500元÷(21張x1000)
    =25.50元，剛好等於成交價；若不乘1000會變成離譜的25,500元/股），這裡
    特別驗證有正確換算成股再加總，不是把「張」當「股」直接用。
    """

    def fake_get(url, params, timeout):
        if url == twse_mod.TWSE_STOCK_DAY_URL:
            return _FakeResponse(_stock_day_payload("115/10/07", "1,000", "100,000"))  # 一般盤：1,000股，均價100
        if url == twse_mod.TWSE_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse(_bft41u_payload([("2330", "1", "105,000")]))  # 盤後：1張(=1,000股)，均價105
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    result = twse_mod.load_average_price("2330", "2026-10-07")

    # (100,000+105,000) / (1,000+1,000) = 102.5
    assert result == 102.5


def test_load_average_price_falls_back_to_regular_session_only_when_no_after_hours_trade(monkeypatch):
    """當天這檔股票沒有盤後定價交易成交時，BFT41U裡查不到這一檔，均價應該
    退回只用一般盤的結果，不是0或錯誤。
    """

    def fake_get(url, params, timeout):
        if url == twse_mod.TWSE_STOCK_DAY_URL:
            return _FakeResponse(_stock_day_payload("115/10/07", "1,000", "100,000"))
        if url == twse_mod.TWSE_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse(_bft41u_payload([]))  # 沒有任何盤後定價交易
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    result = twse_mod.load_average_price("2330", "2026-10-07")

    assert result == 100.0


def test_load_average_price_raises_when_after_hours_endpoint_fails(monkeypatch):
    """BFT41U連線失敗要丟例外：少了盤後定價的量，算出來的均價就不是官方均價（#32）。"""

    def fake_get(url, params, timeout):
        if url == twse_mod.TWSE_STOCK_DAY_URL:
            return _FakeResponse(_stock_day_payload("115/10/07", "1,000", "100,000"))
        if url == twse_mod.TWSE_AFTER_HOURS_FIXED_PRICE_URL:
            raise twse_mod.requests.RequestException("網路逾時")
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    with pytest.raises(ExchangeFetchError, match="網路逾時"):
        twse_mod.load_average_price("2330", "2026-10-07")


def test_load_average_price_raises_when_stock_day_endpoint_fails(monkeypatch):
    """STOCK_DAY連線失敗不能回 None：None 代表「當天無成交」，結算會記成未成交（#32）。"""

    def fake_get(url, params, timeout):
        raise twse_mod.requests.ConnectionError("連不上")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    with pytest.raises(ExchangeFetchError, match="連不上"):
        twse_mod.load_average_price("2330", "2026-10-07", after_hours_data={})


def test_load_closing_prices_raises_on_connection_failure_but_not_on_no_data(monkeypatch):
    """連線失敗丟例外；stat 不是 OK（休市、還沒公布）是「沒資料」，回空 dict。"""

    def fail(url, params, timeout):
        raise twse_mod.requests.Timeout("逾時")

    monkeypatch.setattr(twse_mod.requests, "get", fail)
    with pytest.raises(ExchangeFetchError):
        twse_mod.load_closing_prices("2026-10-07")

    monkeypatch.setattr(twse_mod.requests, "get", lambda url, params, timeout: _FakeResponse({"stat": "很抱歉，沒有符合條件的資料!"}))
    assert twse_mod.load_closing_prices("2026-10-07") == {}


def test_load_average_price_returns_none_when_no_regular_session_data(monkeypatch):
    def fake_get(url, params, timeout):
        if url == twse_mod.TWSE_STOCK_DAY_URL:
            return _FakeResponse({"stat": "OK", "data": []})
        if url == twse_mod.TWSE_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse(_bft41u_payload([]))
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    assert twse_mod.load_average_price("2330", "2026-10-07") is None


def test_load_average_prices_batch_fetches_after_hours_endpoint_only_once(monkeypatch):
    """批次查多檔股票時，BFT41U對整個市場只打一次，不是每檔股票各打一次。"""

    call_count = {"bft41u": 0, "stock_day": 0}

    def fake_get(url, params, timeout):
        if url == twse_mod.TWSE_STOCK_DAY_URL:
            call_count["stock_day"] += 1
            code = params["stockNo"]
            return _FakeResponse(_stock_day_payload("115/10/07", "1,000", "100,000" if code == "2330" else "200,000"))
        if url == twse_mod.TWSE_AFTER_HOURS_FIXED_PRICE_URL:
            call_count["bft41u"] += 1
            return _FakeResponse(_bft41u_payload([("2330", "1", "105,000")]))  # 1張(=1,000股)
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(twse_mod.requests, "get", fake_get)

    result = twse_mod.load_average_prices(["2330", "2454"], "2026-10-07")

    assert call_count["bft41u"] == 1  # 全市場一次查完，不是逐檔各查一次
    assert call_count["stock_day"] == 2  # STOCK_DAY本來就是逐檔查
    assert result["2330"] == 102.5
    assert result["2454"] == 200.0  # 2454沒有盤後定價交易成交，退回一般盤均價
