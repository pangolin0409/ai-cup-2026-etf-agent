"""大盤研判（market_view）的黑板、模板、規則檢查、LLM 撰寫，以及 0050 不能用到 T 日行情。
全部用假的 LLM client / 假的 yfinance，不連網路。"""

import pandas as pd

from test_dplan_writer import _final_state, _risk_off_state
from test_inference_narrator import FakeJudge, FakeWriter

from utils.data import market_data
from utils.dplan.builder import build_dplan
from utils.dplan.reasoning import build_market_view
from utils.dplan.validation import validate_dplan
from utils.data.market_data import MarketDataLoader
from utils.dplan.market_view_narrator import (
    build_market_blackboard,
    check_market_rules,
    fallback_market_text,
    narrate_market_view,
)

MARKET = {
    "index_change_pct": -0.0013,
    "index_as_of_date": "2026-10-12",
    "index_data_available": True,
    "is_large_decline": False,
    "volatility_level": "NORMAL",
}
RISK_OFF = {"active": True, "sox_cumulative_return_pct": -7.11, "sox_as_of_date": "2026-10-12"}
SUMMARY = {"total_buy_cost": 120_000_000.0, "total_sell_proceeds": 80_000_000.0, "cash_ratio": 0.142}


def _blackboard(market=MARKET, risk_off=RISK_OFF, exposure="hold"):
    return build_market_blackboard(
        market_condition=market,
        semiconductor_risk_off=risk_off,
        regime="neutral",
        stance="neutral",
        net_exposure_intent=exposure,
        allocation_summary=SUMMARY,
        target_cash_pct_range=[0.127, 0.157],
    )


GOOD = {
    "logic": "前一交易日（2026-10-12）台股大盤代理 0050 漲跌 -0.13%，漲跌幅不大、沒有明確方向，研判市場中性；"
    "今日委託買賣大致持平，委託後預估現金比例 14.2%，操作姿態中性。",
    "counter_evidence": "雖然費城半導體指數近 5 個交易日累積報酬 -7.11%、半導體防禦模式啟動，"
    "但台股大盤沒有明確方向，因此僅調降半導體持股，整體姿態維持中性。",
}


def test_mv01_fallback_text_has_date_and_no_internal_wording():
    logic, counter = fallback_market_text(_blackboard())
    assert "前一交易日（2026-10-12）" in logic and "今日漲跌" not in logic
    for internal in ("本節", "反推", "先驗", "neutral", "乘以", "O:"):
        assert internal not in logic and internal not in (counter or "")
    assert "半導體防禦模式啟動" in counter  # SOX 走弱但大盤中性：方向相反要交代


def test_mv02_stance_follows_actual_net_exposure():
    buy_heavy = {"total_buy_cost": 100_000.0, "total_sell_proceeds": 0.0, "cash_ratio": 0.1}
    sell_heavy = {"total_buy_cost": 0.0, "total_sell_proceeds": 100_000.0, "cash_ratio": 0.2}
    big_rally = {**MARKET, "index_change_pct": 0.02}  # 大盤大漲（risk_on）但今日淨賣超
    assert build_market_view(MARKET, "O1", buy_heavy, 1_000_000.0)["stance"] == "aggressive"

    view = build_market_view(big_rally, "O1", sell_heavy, 1_000_000.0)
    assert view["regime"] == "risk_on" and view["stance"] == "defensive"
    assert "風險偏好，但今日委託淨賣超" in view["counter_evidence"]


def test_mv03_rules_catch_today_wording_codes_numbers_and_missing_counter():
    bad = {"logic": GOOD["logic"].replace("前一交易日（2026-10-12）", "今日") + "regime 為 neutral，現金 30%。", "counter_evidence": None}
    problems = "；".join(check_market_rules(bad, _blackboard()))
    for expected in ("今日", "regime", "neutral", "30", "counter_evidence"):
        assert expected in problems
    assert check_market_rules(GOOD, _blackboard()) == []


def test_mv04_judge_rejection_feeds_back_and_retries():
    writer, judge = FakeWriter([GOOD]), FakeJudge(["NO: 文字說轉為防禦，與操作姿態中性矛盾", "YES"])
    result = narrate_market_view(_blackboard(), writer, judge, max_rewrites=2)
    assert result["source"] == "llm" and result["attempts"] == 2
    assert "轉為防禦" in writer.prompts[1]


def test_mv05_build_dplan_uses_llm_market_text_and_validates():
    state = _risk_off_state(active=True)
    llm_result = {"narrative": {"logic": "x" * 80, "counter_evidence": "y" * 30}, "source": "llm", "attempts": 1, "failures": []}
    dplan = build_dplan(
        state, "TEAM_TEST", "2026-09-18T08:00:00+08:00",
        narrator=lambda blackboards: {}, market_narrator=lambda blackboard: llm_result,
    )
    assert dplan["market_view"]["logic"] == "x" * 80
    assert dplan["market_view"]["counter_evidence"] == "y" * 30
    validate_dplan(dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"])


def test_mv06_market_observation_says_data_missing_instead_of_fake_zero():
    state = _final_state()
    state["market_condition"] = {**state["market_condition"], "index_data_available": False, "index_as_of_date": None}
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    assert "資料未取得" in dplan["observations"][0]["statement"]
    assert "資料未取得" in dplan["market_view"]["logic"]


def _fake_0050(monkeypatch, bar_dates, closes, exchange_quotes=None):
    """假的 yfinance（只有指定的K棒）與假的交易所行情；回傳記錄 yfinance end 參數的 dict。"""

    requested = {}

    class FakeTicker:
        def __init__(self, symbol):
            pass

        def history(self, start, end, auto_adjust):
            requested["end"] = end
            index = pd.to_datetime(bar_dates).tz_localize("Asia/Taipei")
            frame = pd.DataFrame({"Open": closes, "High": closes, "Low": closes, "Close": closes}, index=index)
            return frame[frame.index < pd.Timestamp(end).tz_localize("Asia/Taipei")]

    monkeypatch.setattr(market_data.yf, "Ticker", FakeTicker)
    monkeypatch.setattr(
        market_data.twse_data, "load_daily_quotes", lambda date: {"0050": (exchange_quotes or {})[date]} if date in (exchange_quotes or {}) else {}
    )
    return requested


def test_mv07_market_condition_never_uses_trade_date_bar(monkeypatch):
    """D-Plan 在 T 日開盤前寫：抓 0050 時 end（不含）必須是 T，T 日當天的K棒不能用。"""

    requested = _fake_0050(monkeypatch, ["2026-10-08", "2026-10-12", "2026-10-13"], [101.0, 100.0, 90.0])
    condition = MarketDataLoader.__new__(MarketDataLoader).load_market_condition("2026-10-13")

    assert requested["end"] == "2026-10-13"
    assert condition["index_as_of_date"] == "2026-10-12"
    assert condition["index_change_pct"] == round(100.0 / 101.0 - 1, 4)  # 不是 10/13 當天的 -10%


def test_mv08_missing_previous_day_bar_filled_from_exchange(monkeypatch):
    """★ 2026-10-14 實測：yfinance 的 0050 漏掉 10/13，系統把 10/12 當前一交易日、漏看 -2.09%。
    前一交易日由交易日曆決定，缺的K棒用交易所行情補。"""

    quote_1013 = {"Open": 112.55, "High": 113.2, "Low": 111.9, "Close": 112.4}
    _fake_0050(monkeypatch, ["2026-10-08", "2026-10-12"], [114.95, 114.8], {"2026-10-13": quote_1013})
    condition = MarketDataLoader.__new__(MarketDataLoader).load_market_condition("2026-10-14")

    assert condition["index_as_of_date"] == "2026-10-13"
    assert condition["index_change_pct"] == round(112.4 / 114.8 - 1, 4)  # -2.09%
    assert condition["volatility_level"] == "HIGH"


def test_mv09_missing_bar_without_exchange_data_is_marked_unavailable(monkeypatch):
    """交易所也查不到就照實標「資料未取得」，不拿更舊的日子充數。"""

    _fake_0050(monkeypatch, ["2026-10-08", "2026-10-12"], [114.95, 114.8])
    condition = MarketDataLoader.__new__(MarketDataLoader).load_market_condition("2026-10-14")

    assert condition["index_data_available"] is False and condition["index_as_of_date"] is None
