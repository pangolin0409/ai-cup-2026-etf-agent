"""限制帳寫入點 ①②③（ADR-0013）：開工、Selector、Strategist 各寫哪些筆；不變量 L2。"""

import pytest

from conftest import StubGeminiClient, make_indicators
from test_selector import _write_layer3_fixture

from config import settings
from agents.selector import SelectorAgent
from agents.strategist import StrategistAgent
from orchestrator import open_trade_limits_node
from utils.rules.trade_limit_writers import opening_limits
from utils.rules.trade_limits import RULE_CASH_MAX, append_limits, effective_bounds

ACCOUNT_VALUE = 1_000_000.0


def _by_kind(limits: list, kind: str) -> dict:
    return {limit["code"]: limit for limit in limits if limit["kind"] == kind}


def _opening_state(**overrides) -> dict:
    state = {
        "date": "2026-10-21",
        "account_value": ACCOUNT_VALUE,
        "candidate_pool": [{"code": "2330", "sector": "半導體業"}, {"code": "2317", "sector": "其他電子業"}],
        "current_holdings": {"2330": {"shares": 1000, "avg_cost": 100.0, "holding_days": 3}},
        "market_data": {
            "2330": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50),
            "2317": make_indicators(close=50, ma20=50, ma60=50, k=50, d=50),
        },
        "reentry_cooldown_tracker": {},
        "semiconductor_risk_off": {"active": False},
    }
    state.update(overrides)
    return state


# TLW-01：開工寫單股上限與單日變動上限，候選池＋持股＋電信白名單都有
def test_opening_writes_single_stock_and_shift_limits():
    limits = open_trade_limits_node(_opening_state())["trade_limits"]
    single_stock = _by_kind(limits, "single_stock_limit")
    assert set(single_stock) == {"2330", "2317"} | set(settings.TELECOM_DEFENSIVE_WHITELIST)
    assert single_stock["2330"]["max_weight"] == pytest.approx(settings.TSMC_ALLOCATION_LIMIT * settings.BUY_CAP_RATIO)
    assert single_stock["2317"]["max_weight"] == pytest.approx(settings.OTHER_STOCK_ALLOCATION_LIMIT * settings.BUY_CAP_RATIO)

    shift = _by_kind(limits, "shift_cap")["2330"]
    current_weight = 1000 * 100 / ACCOUNT_VALUE
    assert shift["max_weight"] == pytest.approx(current_weight + settings.MAX_DAILY_ALLOCATION_SHIFT_PCT)
    assert shift["min_weight"] == pytest.approx(max(current_weight - settings.MAX_DAILY_ALLOCATION_SHIFT_PCT, 0.0))


# TLW-06：★ 加碼留緩衝：空手最多買到上限 × BUY_CAP_RATIO；已在緩衝與上限之間的不加不砍；超過官方上限才砍回上限
def test_opening_single_stock_limit_leaves_buy_buffer():
    weights = {"BUF": 0.095, "OVER": 0.103}
    limits = opening_limits(["NEW", "BUF", "OVER"], weights, set(), set())
    single_stock = _by_kind(limits, "single_stock_limit")

    assert single_stock["NEW"]["max_weight"] == pytest.approx(0.09)
    assert single_stock["BUF"]["max_weight"] == pytest.approx(0.095)
    assert single_stock["OVER"]["max_weight"] == pytest.approx(settings.OTHER_STOCK_ALLOCATION_LIMIT)


# TLW-02：冷卻期中的空手股票上限 0；半導體防禦時半導體不加碼
def test_opening_writes_cooldown_and_risk_off_limits(monkeypatch):
    monkeypatch.setattr(settings, "REENTRY_COOLDOWN_TRADING_DAYS", 2)
    state = _opening_state(
        reentry_cooldown_tracker={"2317": "2026-10-20"},
        semiconductor_risk_off={"active": True},
    )
    limits = open_trade_limits_node(state)["trade_limits"]
    assert _by_kind(limits, "reentry_cooldown")["2317"]["max_weight"] == 0.0
    assert _by_kind(limits, "risk_off_semiconductor")["2330"]["max_weight"] == pytest.approx(0.1)


# TLW-03：Selector 排除的股票寫「不加碼」，空手候補寫上限 0 且只可為現金／檔數讓步
def test_selector_writes_exclusion_and_bench_limits(tmp_path, monkeypatch):
    codes = [f"C{i}" for i in range(settings.SELECTOR_TARGET_MIN)]
    bench_code = "B0"
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=codes + ["HOT"], stage2_codes=codes + [bench_code])
    market_data = {code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for code in codes + [bench_code]}
    market_data["HOT"] = make_indicators(close=100, ma20=100, ma60=100, k=95, d=80, k_90_percentile=90)
    state = {"market_data": market_data, "decision_sources": {}, "current_holdings": {}, "account_value": ACCOUNT_VALUE}

    limits = SelectorAgent().run(state)["trade_limits"]
    assert _by_kind(limits, "selector_exclusion")["HOT"]["max_weight"] == 0.0
    bench = _by_kind(limits, "bench")[bench_code]
    assert bench["max_weight"] == 0.0 and RULE_CASH_MAX in bench["relaxable_for"]


def _strategist_state() -> dict:
    holdings = {
        "LOSS": {"shares": 1000, "avg_cost": 100.0, "holding_days": 10},
        "HALF": {"shares": 1000, "avg_cost": 50.0, "holding_days": 10, "position_tag": "Half_Hold"},
    }
    return {
        "market_data": {
            "LOSS": make_indicators(close=80, ma20=90, ma60=100, k=40, d=50),
            "HALF": make_indicators(close=50, ma20=50, ma60=50, k=50, d=50),
        },
        "current_holdings": holdings,
        "account_value": ACCOUNT_VALUE,
        "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
        "selected_stocks": [],
        "decision_sources": {},
    }


# TLW-04：Strategist 的 SELL 上限＝持股 ×（1 − 賣出比例），不可讓步；Half_Hold 只可為現金讓步
def test_strategist_writes_sell_and_half_hold_limits():
    result = StrategistAgent(gemini_client=StubGeminiClient()).run(_strategist_state())
    limits = result["trade_limits"]
    sell = _by_kind(limits, "sell_signal")["LOSS"]
    sell_amount = result["signal_analysis"]["LOSS"]["position_action"]["sell_amount"]
    assert sell["max_weight"] == pytest.approx(0.08 * (1 - sell_amount))
    assert sell["relaxable_for"] == []
    half_hold = _by_kind(limits, "half_hold_no_add")["HALF"]
    assert half_hold["max_weight"] == pytest.approx(0.05)
    assert half_hold["relaxable_for"] == [RULE_CASH_MAX]


# TLW-05（不變量 L2）：各節點只寫自己的筆，by 等於寫入它的組件
def test_each_writer_only_appends_its_own_limits(tmp_path, monkeypatch):
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=["2317"], stage2_codes=["2317"])
    opening = open_trade_limits_node(_opening_state())["trade_limits"]
    selector = SelectorAgent().run(_opening_state(decision_sources={}))["trade_limits"]
    strategist = StrategistAgent(gemini_client=StubGeminiClient()).run(_strategist_state())["trade_limits"]

    assert {limit["by"] for limit in opening} == {"opening"}
    assert {limit["by"] for limit in selector} <= {"selector"}
    assert {limit["by"] for limit in strategist} == {"strategist"}

    ledger = append_limits(append_limits([], opening), strategist)
    assert ledger[: len(opening)] == append_limits([], opening)  # 後寫的不改先寫的
    assert effective_bounds(ledger, "LOSS").upper == pytest.approx(_by_kind(strategist, "sell_signal")["LOSS"]["max_weight"])
