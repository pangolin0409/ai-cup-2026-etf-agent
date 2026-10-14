"""大盤研判（market_view）的黑板、模板、規則檢查、LLM 撰寫，以及 0050 不能用到 T 日行情。
全部用假的 LLM client / 假的 yfinance，不連網路。"""

import pandas as pd

from test_dplan_writer import _final_state, _risk_off_state
from test_inference_narrator import FakeJudge, FakeWriter

from utils import market_data
from utils.dplan_writer import build_dplan, build_market_view, validate_dplan
from utils.market_data import MarketDataLoader
from utils.market_view_narrator import (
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


def test_mv07_market_condition_never_uses_trade_date_bar(monkeypatch):
    """D-Plan 在 T 日開盤前寫：抓 0050 時 end（不含）必須是 T，資料日期照實回報。"""

    requested = {}

    class FakeTicker:
        def __init__(self, symbol):
            pass

        def history(self, start, end, auto_adjust):
            requested["end"] = end
            index = pd.to_datetime(["2026-10-07", "2026-10-08", "2026-10-12"])
            return pd.DataFrame({"Close": [100.0, 101.0, 100.0]}, index=index)

    monkeypatch.setattr(market_data.yf, "Ticker", FakeTicker)
    condition = MarketDataLoader.__new__(MarketDataLoader).load_market_condition("2026-10-13")

    assert requested["end"] == "2026-10-13"
    assert condition["index_as_of_date"] == "2026-10-12"
    assert condition["index_change_pct"] == round(100.0 / 101.0 - 1, 4)
    assert condition["index_data_available"] is True
