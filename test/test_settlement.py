"""2026-10-12 拆成「T 開盤前寫 D-Plan（main.py）／T 收盤後結算（settle.py）」
兩段之後新增的測試：交易所收盤價解析、委託股數改用交易所前日收盤價、結算前置
檢查，以及 settle.py 照實際繳交的 D-Plan 委託結算。全部替換網路請求，不連網路。
"""

import json

import pytest

import settle as settle_module
from config import settings
from conftest import settle_with_matching_datapack
from utils.data import market_data as market_data_module
from utils.settle import settlement
from utils.data import tpex_data, twse_data
from utils.data.exchange_common import ExchangeFetchError
from utils.data.market_data import MarketDataLoader
from utils.settle.settlement import (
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
    monkeypatch.setattr(settings, "DATAPACKS_DIR", tmp_path / "datapacks")
    monkeypatch.setattr(settings, "WARNING_LOG_PATH", tmp_path / "warning_log.json")
    monkeypatch.setattr(settings, "TEAM_ID", "TEAM_TEST")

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


# SETL-06: ★ 練習模式照繳交的委託、用 T 日均價模擬結算，再產生資料包走匯入流程；
# 重跑（--force-rollover）從計畫紀錄的盤前持倉重算，結果一樣，不會把同一天的交易疊加兩次
def test_setl06_settle_executes_submitted_orders_and_rerun_is_idempotent(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    first = settle_with_matching_datapack("2026-10-08")["snapshot"]
    sell_value = 2000 * 44.0
    expected_cash = 1_000_000.0 + sell_value - sell_value * 0.004425
    assert first["holdings"]["2890"]["shares"] == 3000
    assert abs(first["cash"] - expected_cash) < 0.01
    assert abs(first["account_value"] - (expected_cash + 3000 * 44.05)) < 0.01

    with pytest.raises(settle_module.PortfolioAlreadyRolledForwardError):
        settle_with_matching_datapack("2026-10-08")
    rerun = settle_with_matching_datapack("2026-10-08", force=True)["snapshot"]
    assert rerun["holdings"] == first["holdings"]
    assert rerun["cash"] == first["cash"]


# SETL-07: ★ D-Plan 沒寫出來（驗證沒過）＝主辦方沒收到委託，持股原封不動
def test_setl07_no_dplan_means_no_trades(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[], dplan_submitted=False)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    result = settle_with_matching_datapack("2026-10-08")
    assert result["pack"]["prev_day_orders"]["outcome"] == "none"
    assert result["snapshot"]["holdings"]["2890"]["shares"] == 5000
    assert result["snapshot"]["cash"] == 1_000_000.0


# SETL-08: 持倉檔在寫 D-Plan 之後被改過（日期對不上）就拒絕結算
def test_setl08_settle_rejects_portfolio_changed_after_plan(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[])
    settings.CURRENT_PORTFOLIO_PATH.write_text(json.dumps({"date": "2026-10-01", "holdings": {}}), encoding="utf-8")

    with pytest.raises(SettlementError, match="對不上"):
        settle_with_matching_datapack("2026-10-08")


# SETL-09: ★ T 日收盤行情還沒公布（交易所查不到）就拒絕結算，不能把所有委託都當成未成交
def test_setl09_fetch_prices_refuses_when_exchange_data_missing(monkeypatch):
    monkeypatch.setattr(settlement, "load_official_stock_universe", lambda: {"2890": {"market_type": "上市"}})
    monkeypatch.setattr(settlement.twse_data, "load_closing_prices", lambda date: {})

    with pytest.raises(SettlementError, match="TWSE 查不到"):
        settlement.fetch_settlement_prices("2026-10-12", ["2890"], {})



# --- 資料包（DataPack）匯入 ---


def _official_pack(**overrides) -> dict:
    """照 official_doc/DataPack_規格書_v4.3.md §3.1 的格式組一份資料包（10/8 結算、交 10/12）。"""

    pack = {
        "schema_version": "3.0",
        "doc_type": "DataPack",
        "team_id": "TEAM_TEST",
        "trade_date": "2026-10-12",
        "as_of_date": "2026-10-08",
        "generated_at": "2026-10-08T18:58:18+08:00",
        "missing": [],
        "prev_day_orders": {"outcome": "executed", "void_reasons": [], "excluded_codes": []},
        "account": {
            "cash": 1_087_500.0, "cash_ratio_tradable": 0.4, "nav_tradable": 1_219_650.0,
            "aum": 1_219_650.0, "receivable_cash": 0.0, "holdings_count": 1,
        },
        "holdings": [{"code": "2890", "shares": 3000, "receivable_shares": 0, "close_price": 44.05, "tradable_weight": 0.108}],
        "compliance": {"violations": 0, "notices": 0, "incidents": []},
    }
    pack.update(overrides)
    return pack


def _write_pack(tmp_path, pack) -> str:
    path = tmp_path / "downloaded_datapack.json"
    path.write_text(json.dumps(pack), encoding="utf-8")
    return str(path)


# SETL-10: ★ 正式模式：股數、現金、淨值以資料包為準；成本價等輔助欄位來自自己的模擬；兩邊差異列出來
def test_setl10_official_import_uses_datapack_numbers_and_reports_differences(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    result = settle_module.settle_official(_write_pack(tmp_path, _official_pack()))
    snapshot = result["snapshot"]

    assert snapshot["date"] == "2026-10-08"
    assert snapshot["cash"] == 1_087_500.0  # 資料包的現金，不是自己模擬的
    assert snapshot["account_value"] == 1_219_650.0  # nav_tradable
    assert snapshot["holdings"]["2890"]["shares"] == 3000
    assert snapshot["holdings"]["2890"]["avg_cost"] == 40.0  # 賣出不改成本，來自自己的紀錄
    assert any("現金" in line for line in result["differences"])  # 自己模擬的現金不是 1,087,500
    assert (settings.REPORTS_DIR / "2026-10-08" / "datapack_2026-10-12.json").exists()  # 作業日資料夾


# SETL-11: ★ 資料包說委託整批作廢：持股不變，自己模擬也要當成沒有委託（不能以為賣掉了）
def test_setl11_voided_orders_mean_no_trades(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})
    pack = _official_pack(
        prev_day_orders={"outcome": "voided", "void_reasons": ["compliance_fail"], "excluded_codes": []},
        account={"cash": 1_000_000.0, "nav_tradable": 1_220_250.0, "aum": 1_220_250.0, "receivable_cash": 0.0},
        holdings=[{"code": "2890", "shares": 5000, "receivable_shares": 0, "close_price": 44.05, "tradable_weight": 0.18}],
    )

    result = settle_module.settle_official(_write_pack(tmp_path, pack))

    assert result["snapshot"]["holdings"]["2890"]["shares"] == 5000
    assert result["differences"] == []  # 自己模擬也當成作廢，兩邊一致
    from utils.data.datapack import describe_prev_day_orders
    assert "整批作廢" in describe_prev_day_orders(pack)


# SETL-12: 前一交易日結算尚未產生（missing 含 prev_settlement）：拒絕匯入，提示稍後重新下載
def test_setl12_missing_prev_settlement_is_rejected(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[])
    pack = _official_pack(as_of_date=None, missing=["prev_settlement"], account=None, holdings=None)

    with pytest.raises(settle_module.DataPackError, match="重新下載"):
        settle_module.settle_official(_write_pack(tmp_path, pack))


# SETL-13: 隊伍代號不符就拒絕（下載到別隊的檔、或 TEAM_ID 設錯）
def test_setl13_team_id_mismatch_is_rejected(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[])
    with pytest.raises(settle_module.DataPackError, match="TEAM_ID"):
        settle_module.settle_official(_write_pack(tmp_path, _official_pack(team_id="TEAM_OTHER")))


# SETL-14: ★ 第一個交易日的資料包（as_of_date 為 null、全現金）直接當期初帳本，不用手動重設
def test_setl14_first_day_datapack_bootstraps_portfolio(tmp_path, monkeypatch):
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders=[])
    pack = _official_pack(
        trade_date="2026-10-27", as_of_date=None,
        prev_day_orders={"outcome": "none", "void_reasons": [], "excluded_codes": []},
        account={"cash": 1e9, "cash_ratio_tradable": 1.0, "nav_tradable": 1e9, "aum": 1e9, "receivable_cash": 0.0, "holdings_count": 0},
        holdings=[],
    )

    snapshot = settle_module.settle_official(_write_pack(tmp_path, pack))["snapshot"]

    assert snapshot["holdings"] == {} and snapshot["cash"] == 1e9
    assert snapshot["date"] == "2026-10-22"  # 10/27 前一交易日（10/23 休市、10/26 補假），main.py 的檢查才會通過
    ensure_portfolio_settled_for_plan(snapshot, "2026-10-27")


# SETL-15: ★ 超賣檢查讀資料包庫存（賣出上限），練習模式產生的模擬資料包也通過格式檢查
def test_setl15_mock_datapack_valid_and_used_as_sell_limit(tmp_path, monkeypatch):
    from utils.data.datapack import validate_datapack
    from utils.data.holdings_reconciliation import fetch_official_holdings

    orders = [{"ticker": "2890", "side": "SELL", "shares": 2000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})

    pack = settle_with_matching_datapack("2026-10-08")["pack"]

    assert pack["trade_date"] == "2026-10-12" and pack["as_of_date"] == "2026-10-08"  # 10/9 休市
    assert validate_datapack(pack, "TEAM_TEST") == []
    assert fetch_official_holdings("2026-10-12") == {"2890": 3000}
    assert fetch_official_holdings("2026-10-13") is None  # 沒有那天的資料包 → 退回自己的帳本


# SETL-16: ★ 前一日委託結果 unknown、其實沒成交（資料包股數＝盤前）：成本價、持有天數沿用盤前，
# 不能拿「照已成交模擬」的加權成本（硬停損會用錯基準，#21）
def test_setl16_unknown_outcome_not_filled_keeps_pre_trade_cost(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "BUY", "shares": 1000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})
    pack = _official_pack(
        prev_day_orders={"outcome": "unknown", "void_reasons": [], "excluded_codes": []},
        account={"cash": 1_000_000.0, "nav_tradable": 1_220_250.0, "aum": 1_220_250.0, "receivable_cash": 0.0},
        holdings=[{"code": "2890", "shares": 5000, "receivable_shares": 0, "close_price": 44.05, "tradable_weight": 0.18}],
    )

    holding = settle_module.settle_official(_write_pack(tmp_path, pack))["snapshot"]["holdings"]["2890"]

    assert holding["shares"] == 5000
    assert holding["avg_cost"] == 40.0  # 盤前成本，不是跟 44 元加權後的成本
    assert holding["holding_days"] == 3  # 盤前 2 天 +1


# SETL-17: 前一日委託結果 unknown、其實有成交（資料包股數＝模擬）：照模擬的成本價（含這次買進）
def test_setl17_unknown_outcome_filled_uses_simulated_cost(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "BUY", "shares": 1000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_prices(monkeypatch, {"2890": {"average_price": 44.0, "close": 44.05}})
    pack = _official_pack(
        prev_day_orders={"outcome": "unknown", "void_reasons": [], "excluded_codes": []},
        holdings=[{"code": "2890", "shares": 6000, "receivable_shares": 0, "close_price": 44.05, "tradable_weight": 0.2}],
    )

    holding = settle_module.settle_official(_write_pack(tmp_path, pack))["snapshot"]["holdings"]["2890"]

    assert holding["shares"] == 6000
    assert holding["avg_cost"] > 40.0  # 5000 股 40 元＋1000 股 44 元加權


def _stub_exchange(monkeypatch, closes=None, average_prices=None, fail=None):
    """交易所端點：fail 給 "close"／"average" 時那一支丟連線失敗，其餘回傳給定值。"""

    def respond(kind, value):
        def fetch(*args, **kwargs):
            if fail == kind:
                raise ExchangeFetchError("TWSE 連線逾時")
            return dict(value or {})
        return fetch

    monkeypatch.setattr(settlement, "load_official_stock_universe", lambda: {})  # 全部當上市
    monkeypatch.setattr(twse_data, "load_closing_prices", respond("close", closes))
    monkeypatch.setattr(twse_data, "load_average_prices", respond("average", average_prices))


# SETL-18: ★ 結算時均價連線失敗要拒絕結算，不能把有成交的委託記成未成交（成本價會錯，#32）
@pytest.mark.parametrize("fail", ["close", "average"])
def test_setl18_exchange_connection_failure_refuses_settlement(monkeypatch, fail):
    _stub_exchange(monkeypatch, closes={"2890": 44.05}, average_prices={"2890": 44.0}, fail=fail)

    with pytest.raises(SettlementError, match="連線失敗.*TWSE 連線逾時"):
        settlement.fetch_settlement_prices("2026-10-08", ["2890"], {"2890": 44.65})


# SETL-19: 均價查不到但連線正常＝當天無成交（停牌），照常結算，均價留 None 給 settle_positions 當未成交
def test_setl19_no_trade_day_is_not_a_connection_failure(monkeypatch):
    _stub_exchange(monkeypatch, closes={"2890": 44.05, "6669": 2600.0}, average_prices={"2890": 44.0})

    prices, warnings = settlement.fetch_settlement_prices("2026-10-08", ["2890", "6669"], {})

    assert prices == {
        "2890": {"average_price": 44.0, "close": 44.05},
        "6669": {"average_price": None, "close": 2600.0},
    }
    assert warnings == []


# SETL-20: ★ 正式模式均價連線失敗：成本價退用資料包收盤價加權（不是沿用盤前成本），警告要留原因
def test_setl20_official_connection_failure_estimates_cost_with_close(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "BUY", "shares": 1000, "decision_ref": "D1"}]
    _write_plan_and_portfolio(tmp_path, monkeypatch, orders)
    _stub_exchange(monkeypatch, closes={"2890": 44.05}, fail="average")
    pack = _official_pack(
        holdings=[{"code": "2890", "shares": 6000, "receivable_shares": 0, "close_price": 44.05, "tradable_weight": 0.2}],
    )

    result = settle_module.settle_official(_write_pack(tmp_path, pack))

    # (5000 股 × 40 + 1000 股 × 44.05) ÷ 6000 = 40.675
    assert result["snapshot"]["holdings"]["2890"]["avg_cost"] == pytest.approx(40.675, abs=0.01)
    assert any("TWSE 連線逾時" in w for w in result["warnings"])


# --- 資料包由使用者放進作業日資料夾，settle.py 去找（#33）---


def _place_pack(root, pack, filename="DataPack_16_2026-10-12.json"):
    """照使用者的放法：主辦方原檔名放進 {根目錄}/{作業日}/（10/8 結算、交 10/12）。"""

    folder = root / "2026-10-08"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / filename).write_text(json.dumps(pack), encoding="utf-8")
    return folder / filename


# SETL-21: ★ 找不到資料包就報錯，訊息寫出要放哪個資料夾；系統不自己模擬一份
def test_setl21_missing_datapack_raises_with_folder(monkeypatch):
    from utils.data.datapack import DataPackError, find_datapack_to_settle

    with pytest.raises(DataPackError, match="2026-10-08"):
        find_datapack_to_settle("2026-10-08")


# SETL-22: ★ 測試模式也找正式的 reports/{作業日}/（測試帳戶資料包使用者放那裡）；正式模式不找測試目錄
def test_setl22_search_folders_by_mode(monkeypatch):
    from utils.data.datapack import find_datapack_to_settle

    placed = _place_pack(settings.OFFICIAL_REPORTS_DIR, _official_pack())
    monkeypatch.setattr(settings, "TEST_MODE", True)
    assert find_datapack_to_settle("2026-10-08") == placed

    monkeypatch.setattr(settings, "TEST_MODE", False)
    with pytest.raises(settle_module.DataPackError):
        find_datapack_to_settle("2026-10-08")


# SETL-23: ★ 同一天有兩份內容不同的資料包、或結算日對不上，都拒絕，請人處理
def test_setl23_ambiguous_or_wrong_date_pack_rejected():
    from utils.data.datapack import DataPackError, find_datapack_to_settle

    _place_pack(settings.REPORTS_DIR, _official_pack())
    _place_pack(settings.REPORTS_DIR, _official_pack(generated_at="2026-10-08T20:00:00+08:00"), "datapack_2026-10-12.json")
    with pytest.raises(DataPackError, match="內容不同"):
        find_datapack_to_settle("2026-10-08")

    _place_pack(settings.REPORTS_DIR, _official_pack(as_of_date="2026-10-07"), "datapack_2026-10-12.json")
    (settings.REPORTS_DIR / "2026-10-08" / "DataPack_16_2026-10-12.json").unlink()
    with pytest.raises(DataPackError, match="結算日是 2026-10-07"):
        find_datapack_to_settle("2026-10-08")


# SETL-24: 第一個交易日的資料包 as_of_date 是 null，照樣找得到（放在前一交易日的作業日資料夾）
def test_setl24_first_day_pack_with_null_as_of():
    from utils.data.datapack import find_datapack_to_settle

    placed = _place_pack(settings.REPORTS_DIR, _official_pack(as_of_date=None))
    assert find_datapack_to_settle("2026-10-08") == placed
