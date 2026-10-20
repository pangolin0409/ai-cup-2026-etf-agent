"""utils/data/tpex_data.py：純離線測試，requests.get一律monkeypatch掉，不連真的網路。"""

import pytest

import utils.data.tpex_data as tpex_mod
from utils.data.exchange_common import ExchangeFetchError


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._payload


def _mainboard_row(code: str, shares: str, amount: str) -> dict:
    return {"SecuritiesCompanyCode": code, "TradingShares": shares, "TransactionAmount": amount}


def _off_market_row(code: str, lots: str, amount: str) -> dict:
    # lots單位是「張」(1張=1000股)，跟mainboard的TradingShares單位不同
    return {"SecuritiesCompanyCode": code, "TradeVolume": lots, "TradeAmount": amount}


def test_load_average_prices_includes_after_hours_fixed_price_volume(monkeypatch):
    """官方規則：均價要包含盤後定價交易，不能只讀mainboard的Average欄位
    （那個只反映一般盤）。盤後定價交易的成交數量單位是「張」，這裡驗證有
    正確換算成股再加總，不是把「張」當「股」直接用。
    """

    def fake_get(url, timeout):
        if url == tpex_mod.TPEX_DAILY_CLOSE_QUOTES_URL:
            return _FakeResponse([_mainboard_row("6446", "1000", "100000")])  # 一般盤：1,000股，均價100
        if url == tpex_mod.TPEX_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse([_off_market_row("6446", "1", "105000")])  # 盤後：1張(=1,000股)，均價105
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(tpex_mod.requests, "get", fake_get)

    result = tpex_mod.load_average_prices(["6446"])

    # (100,000+105,000) / (1,000+1,000) = 102.5
    assert result["6446"] == 102.5


def test_load_average_prices_falls_back_to_regular_session_only_when_no_after_hours_trade(monkeypatch):
    def fake_get(url, timeout):
        if url == tpex_mod.TPEX_DAILY_CLOSE_QUOTES_URL:
            return _FakeResponse([_mainboard_row("6446", "1000", "100000")])
        if url == tpex_mod.TPEX_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse([])  # 沒有任何盤後定價交易
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(tpex_mod.requests, "get", fake_get)

    result = tpex_mod.load_average_prices(["6446"])

    assert result["6446"] == 100.0


def test_load_average_prices_raises_when_after_hours_endpoint_fails(monkeypatch):
    """盤後定價連線失敗要丟例外：少了盤後的量，均價就不是官方均價（#32）。"""

    def fake_get(url, timeout):
        if url == tpex_mod.TPEX_DAILY_CLOSE_QUOTES_URL:
            return _FakeResponse([_mainboard_row("6446", "1000", "100000")])
        if url == tpex_mod.TPEX_AFTER_HOURS_FIXED_PRICE_URL:
            raise tpex_mod.requests.RequestException("網路逾時")
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(tpex_mod.requests, "get", fake_get)

    with pytest.raises(ExchangeFetchError, match="網路逾時"):
        tpex_mod.load_average_prices(["6446"])


def test_load_closing_prices_raises_on_connection_failure_but_not_on_wrong_date(monkeypatch):
    """連線失敗丟例外；最新一天不是要的日期屬於「沒資料」，回空 dict。"""

    def fail(url, timeout):
        raise tpex_mod.requests.ConnectionError("連不上")

    monkeypatch.setattr(tpex_mod.requests, "get", fail)
    with pytest.raises(ExchangeFetchError):
        tpex_mod.load_closing_prices("2026-10-08")

    stale_row = {"SecuritiesCompanyCode": "6446", "Date": "1151007", "Close": "100"}
    monkeypatch.setattr(tpex_mod.requests, "get", lambda url, timeout: _FakeResponse([stale_row]))
    assert tpex_mod.load_closing_prices("2026-10-08") == {}


def test_load_average_prices_only_returns_wanted_codes(monkeypatch):
    def fake_get(url, timeout):
        if url == tpex_mod.TPEX_DAILY_CLOSE_QUOTES_URL:
            return _FakeResponse(
                [_mainboard_row("6446", "1000", "100000"), _mainboard_row("OTHER", "500", "50000")]
            )
        if url == tpex_mod.TPEX_AFTER_HOURS_FIXED_PRICE_URL:
            return _FakeResponse([])
        raise AssertionError(f"unexpected url {url}")

    monkeypatch.setattr(tpex_mod.requests, "get", fake_get)

    result = tpex_mod.load_average_prices(["6446"])

    assert list(result.keys()) == ["6446"]


def test_load_average_prices_empty_codes_returns_empty_without_request(monkeypatch):
    def fail_if_called(url, timeout):
        raise AssertionError("不該呼叫requests.get")

    monkeypatch.setattr(tpex_mod.requests, "get", fail_if_called)

    assert tpex_mod.load_average_prices([]) == {}
