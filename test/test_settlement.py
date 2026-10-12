"""2026-10-12 拆成「T 開盤前寫 D-Plan（main.py）／T 收盤後結算（settle.py）」
兩段之後新增的測試：交易所收盤價解析、委託股數改用交易所前日收盤價、結算前置
檢查，以及 settle.py 照實際繳交的 D-Plan 委託結算。全部替換網路請求，不連網路。
"""

import json

import pytest

import settle as settle_module
from config import settings
from utils import market_data as market_data_module
from utils import settlement, tpex_data, twse_data
from utils.market_data import MarketDataLoader
from utils.settlement import (
    SettlementError,
    build_target_plan_from_orders,
    ensure_portfolio_settled_for_plan,
)


class _FakeResponse:
    def __init__(self, payload):
        self._payload = payload

    def raise_for_status(self):
        pass

    def json(self):
        return self._payload


# SETL-01: TWSE MI_INDEX 的個股收盤行情表要找對（一次回傳十幾張表），「--」＝無成交不收
def test_setl01_twse_closing_prices_parse_daily_close_table(monkeypatch):
    payload = {
        "stat": "OK",
        "tables": [
            {"fields": ["指數", "收盤指數"], "data": [["發行量加權股價指數", "23,000.00"]]},
            {
                "fields": ["證券代號", "證券名稱", "成交股數", "成交筆數", "成交金額", "開盤價", "最高價", "最低價", "收盤價"],
                "data": [
                    ["2890", "永豐金", "1", "1", "1", "43.5", "44", "43.5", "43.90"],
                    ["6669", "緯穎", "1", "1", "1", "7,700", "7,850", "7,700", "7,800.00"],
                    ["9999", "無成交", "0", "0", "0", "--", "--", "--", "--"],
                ],
            },
        ],
    }
    monkeypatch.setattr(twse_data.requests, "get", lambda *a, **k: _FakeResponse(payload))

    assert twse_data.load_closing_prices("2026-09-29") == {"2890": 43.90, "6669": 7800.0}


# SETL-02: ★ TPEx 只給最新一天，最新一天不是指定日期時不能拿來用（回傳空）
def test_setl02_tpex_closing_prices_reject_wrong_date(monkeypatch):
    rows = [{"Date": "1151008", "SecuritiesCompanyCode": "5274", "Close": "17485.00"}]
    monkeypatch.setattr(tpex_data.requests, "get", lambda *a, **k: _FakeResponse(rows))

    assert tpex_data.load_closing_prices("2026-10-08") == {"5274": 17485.0}
    assert tpex_data.load_closing_prices("2026-10-07") == {}


# SETL-03: ★ 委託股數用的前日收盤價換成交易所數字（yfinance 除權息會回溯調整，見 2890 實例）；
# 查不到才保留 yfinance 並留下警告
def test_setl03_order_sizing_close_replaced_by_exchange_close(monkeypatch):
    monkeypatch.setattr(market_data_module.twse_data, "load_closing_prices", lambda date: {"2890": 43.90})
    monkeypatch.setattr(market_data_module.tpex_data, "load_closing_prices", lambda date: {})
    official_universe = {"2890": {"market_type": "上市"}, "5274": {"market_type": "上櫃"}}
    market_data = {
        "2890": {"order_sizing_close": 43.57, "order_sizing_date": "2026-09-29", "order_sizing_close_source": "yfinance"},
        "5274": {"order_sizing_close": 17000.0, "order_sizing_date": "2026-09-29", "order_sizing_close_source": "yfinance"},
    }
    errors: list[str] = []

    MarketDataLoader._apply_exchange_order_sizing_close(market_data, official_universe, errors)

    assert market_data["2890"]["order_sizing_close"] == 43.90
    assert market_data["2890"]["order_sizing_close_source"] == "twse"
    assert market_data["5274"]["order_sizing_close"] == 17000.0  # TPEx 查不到 → 保留 yfinance
    assert market_data["5274"]["order_sizing_close_source"] == "yfinance"
    assert len(errors) == 1 and "5274" in errors[0]


# SETL-04: 寫 D-Plan 前持倉要剛好結算到前一個交易日；比賽第一天只有現金時直接放行
def test_setl04_plan_requires_portfolio_settled_through_previous_trading_day():
    holdings = {"2890": {"shares": 1000}}

    ensure_portfolio_settled_for_plan({"date": "2026-10-08", "holdings": holdings}, "2026-10-12")  # 10/9 休市
    ensure_portfolio_settled_for_plan({"date": "", "holdings": {}}, "2026-10-27")  # 期初全現金

    with pytest.raises(SettlementError, match="settle.py --date 2026-10-08"):
        ensure_portfolio_settled_for_plan({"date": "2026-10-07", "holdings": holdings}, "2026-10-12")
    with pytest.raises(SettlementError, match="不能再寫"):
        ensure_portfolio_settled_for_plan({"date": "2026-10-12", "holdings": holdings}, "2026-10-12")


# SETL-05: D-Plan 委託換算成結算用的目標股數（SELL 為負）
def test_setl05_target_plan_from_orders():
    holdings = {"2890": {"shares": 5000}}
    orders = [
        {"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"},
        {"ticker": "6669", "side": "BUY", "shares": 1000, "decision_ref": "D2"},
    ]
    assert build_target_plan_from_orders(holdings, orders) == {
        "2890": {"target_shares": 3000, "current_holding": 5000},
        "6669": {"target_shares": 1000, "current_holding": 0},
    }


def _write_plan_and_portfolio(tmp_path, monkeypatch, orders, dplan_submitted=True):
    monkeypatch.setattr(settings, "CURRENT_PORTFOLIO_PATH", tmp_path / "current_portfolio.json")
    monkeypatch.setattr(settings, "PORTFOLIO_HISTORY_DIR", tmp_path / "portfolio_history")
    monkeypatch.setattr(settings, "PLAN_RECORDS_DIR", tmp_path / "plan_records")

    holdings = {"2890": {"shares": 5000, "avg_cost": 40.0, "holding_days": 2}}
    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps({"date": "2026-10-07", "cash": 1_000_000.0, "account_value": 1_220_000.0, "holdings": holdings}),
        encoding="utf-8",
    )
    settlement.save_plan_record(
        {
            "date": "2026-10-08",
            "portfolio_date": "2026-10-07",
            "current_cash": 1_000_000.0,
            "current_holdings": holdings,
            "orders": orders,
            "dplan_submitted": dplan_submitted,
            "signal_analysis": {},
            "reference_closes": {"2890": 44.65, "6669": 2600.0},
        }
    )


def _stub_prices(monkeypatch, prices):
    monkeypatch.setattr(
        settle_module, "fetch_settlement_prices", lambda date, codes, reference_closes: (prices, [])
    )


# SETL-06: ★ settle.py 照繳交的委託、用 T 日均價結算；重跑（--force-rollover）從計畫紀錄的
# 盤前持倉重算，結果一樣，不會把同一天的交易疊加兩次
def test_setl06_settle_executes_submitted_orders_and_rerun_is_idempotent(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    first = settle_module.settle("2026-10-08")["snapshot"]
    sell_value = 2000 * 44.0
    expected_cash = 1_000_000.0 + sell_value - sell_value * 0.004425
    assert first["holdings"]["2890"]["shares"] == 3000
    assert abs(first["cash"] - expected_cash) < 0.01
    assert abs(first["account_value"] - (expected_cash + 3000 * 44.05)) < 0.01

    with pytest.raises(settle_module.PortfolioAlreadyRolledForwardError):
        settle_module.settle("2026-10-08")
    rerun = settle_module.settle("2026-10-08", force=True)["snapshot"]
    assert rerun["holdings"] == first["holdings"]
    assert rerun["cash"] == first["cash"]


# SETL-07: ★ D-Plan 沒寫出來（驗證沒過）＝主辦方沒收到委託，持股原封不動
def test_setl07_no_dplan_means_no_trades(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[], dplan_submitted=False)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    result = settle_module.settle("2026-10-08")
    assert result["dplan_submitted"] is False
    assert result["snapshot"]["holdings"]["2890"]["shares"] == 5000
    assert result["snapshot"]["cash"] == 1_000_000.0


# SETL-08: 持倉檔在寫 D-Plan 之後被改過（日期對不上）就拒絕結算
def test_setl08_settle_rejects_portfolio_changed_after_plan(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[])
    settings.CURRENT_PORTFOLIO_PATH.write_text(json.dumps({"date": "2026-10-01", "holdings": {}}), encoding="utf-8")

    with pytest.raises(SettlementError, match="對不上"):
        settle_module.settle("2026-10-08")


# SETL-09: ★ T 日收盤行情還沒公布（交易所查不到）就拒絕結算，不能把所有委託都當成未成交
def test_setl09_fetch_prices_refuses_when_exchange_data_missing(monkeypatch):
    monkeypatch.setattr(settlement, "load_official_stock_universe", lambda: {"2890": {"market_type": "上市"}})
    monkeypatch.setattr(settlement.twse_data, "load_closing_prices", lambda date: {})

    with pytest.raises(SettlementError, match="TWSE 查不到"):
        settlement.fetch_settlement_prices("2026-10-12", ["2890"], {})
