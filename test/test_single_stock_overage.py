"""utils/single_stock_overage.py：單股超限5天寬限期的純函數邏輯，不連網路。

對應比賽辦法第六節第(十三)點註3：價格波動造成超標有5個交易日寬限期，加碼造成超標
當天即違規。用小範圍假日期＋monkeypatch隔離，不依賴真實的TWSE_MARKET_HOLIDAYS內容。
"""

from config import settings
from utils import single_stock_overage as overage


def _no_holidays(monkeypatch):
    monkeypatch.setattr(settings, "TWSE_MARKET_HOLIDAYS", set())


def _holdings(code: str, shares: int) -> dict:
    return {code: {"shares": shares, "avg_cost": 100.0, "holding_days": 5}}


def test_calculate_actual_weight_basic():
    current_holdings = _holdings("2317", 100000)  # 100張
    market_data = {"2317": {"order_sizing_close": 100.0}}
    weight = overage.calculate_actual_weight("2317", current_holdings, market_data, account_value=100_000_000)
    assert weight == 0.1  # 100000股 x 100元 = 1000萬，占1億淨值的10%


def test_calculate_actual_weight_missing_price_defaults_zero():
    current_holdings = _holdings("2317", 100000)
    weight = overage.calculate_actual_weight("2317", current_holdings, market_data={}, account_value=100_000_000)
    assert weight == 0.0


def test_limit_for_tsmc_vs_other():
    assert overage.limit_for(settings.TSMC_STOCK_CODE) == settings.TSMC_ALLOCATION_LIMIT
    assert overage.limit_for("2317") == settings.OTHER_STOCK_ALLOCATION_LIMIT


def test_not_over_limit_is_ignored_and_clears_tracker():
    current_holdings = _holdings("2317", 50000)  # 5%，沒超標
    market_data = {"2317": {"order_sizing_close": 100.0}}
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan={}, tracker={"2317": {"over_since": "2026-10-27"}}, date="2026-10-28"
    )
    assert result["immediate_violations"] == []
    assert result["grace_period_codes"] == []
    assert result["expired_violations"] == []
    assert "2317" not in result["updated_tracker"]  # 已經不超標，計時器要被清掉


def test_active_add_while_over_limit_is_immediate_violation():
    current_holdings = _holdings("2317", 120000)  # 12%，超標
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 5000}}  # 今天還在加碼
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, tracker={}, date="2026-10-28"
    )
    assert result["immediate_violations"] == ["2317"]
    assert result["grace_period_codes"] == []
    assert "2317" not in result["updated_tracker"]


def test_price_drift_overage_starts_grace_period(monkeypatch):
    _no_holidays(monkeypatch)
    current_holdings = _holdings("2317", 120000)  # 12%，超標
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 0}}  # 沒加碼，純粹股價漲上去
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, tracker={}, date="2026-10-27"
    )
    assert result["grace_period_codes"] == ["2317"]
    assert result["immediate_violations"] == []
    assert result["expired_violations"] == []
    assert result["updated_tracker"]["2317"]["over_since"] == "2026-10-27"


def test_price_drift_overage_within_5_trading_days_still_grace(monkeypatch):
    _no_holidays(monkeypatch)
    current_holdings = _holdings("2317", 120000)
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 0}}
    # 2026-10-27(二)起算，2026-10-30(五) 剛好是第4個交易日，還在5天寬限期內
    tracker = {"2317": {"over_since": "2026-10-27"}}
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, tracker, date="2026-10-30"
    )
    assert result["grace_period_codes"] == ["2317"]
    assert result["expired_violations"] == []


def test_price_drift_overage_expires_on_6th_trading_day(monkeypatch):
    _no_holidays(monkeypatch)
    current_holdings = _holdings("2317", 120000)
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 0}}
    # 2026-10-27(二)算第1天：10/27,28,29,30,11/2(週一，跳過週末) 是第5天，11/3是第6天
    tracker = {"2317": {"over_since": "2026-10-27"}}
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, tracker, date="2026-11-03"
    )
    assert result["expired_violations"] == ["2317"]
    assert result["grace_period_codes"] == []


def test_new_stock_not_in_tracker_and_not_over_limit_no_op():
    current_holdings = {}
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data={}, account_value=100_000_000, allocation_plan={}, tracker={}, date="2026-10-27"
    )
    assert result == {
        "updated_tracker": {},
        "immediate_violations": [],
        "grace_period_codes": [],
        "expired_violations": [],
    }


def test_zero_shares_holding_clears_tracker():
    """理論上不該發生（賣光了應該從current_holdings移除），但防呆：0股不該被當成超標。"""

    current_holdings = {"2317": {"shares": 0, "avg_cost": 100.0, "holding_days": 0}}
    result = overage.evaluate_single_stock_overage(
        current_holdings, market_data={}, account_value=100_000_000, allocation_plan={},
        tracker={"2317": {"over_since": "2026-10-27"}}, date="2026-10-28",
    )
    assert "2317" not in result["updated_tracker"]


def test_load_overage_tracker_drops_practice_period_entries(tmp_path, monkeypatch):
    """★ 練習期部位的超標起始日不能帶進正賽，寬限期從正賽重新算。"""

    import json

    from config import settings
    from utils.single_stock_overage import load_overage_tracker

    path = tmp_path / "single_stock_overage_tracker.json"
    path.write_text(
        json.dumps({"2330": {"over_since": "2026-10-21"}, "2454": {"over_since": "2026-10-28"}}), encoding="utf-8"
    )
    monkeypatch.setattr(settings, "SINGLE_STOCK_OVERAGE_TRACKER_PATH", path)
    monkeypatch.setattr(settings, "COMPETITION_START", "2026-10-27")

    assert load_overage_tracker() == {"2454": {"over_since": "2026-10-28"}}
