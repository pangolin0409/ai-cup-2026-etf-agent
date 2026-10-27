"""儀表板「D-Plan 體檢」分頁的決策檢查（dashboard/checks_data.py）：矛盾清單、研判 vs 總經、
法說會新鮮度、訊號事後命中率、今日提醒。"""

import pandas as pd
import pytest

from dashboard import checks_data as cd

ACTION_LABELS = {"BUY": "新買", "ADD": "加碼", "TRIM": "減碼", "SELL_ALL": "出清"}
UNIVERSE = {"1802": {"name": "台玻"}, "2412": {"name": "中華電"}}


def _signals() -> dict:
    return {
        "A": {"action": "BUY", "confidence": 0.9},
        "B": {"action": "BUY", "confidence": 0.8},
        "C": {"action": "BUY", "confidence": 0.85},
        "D": {"action": "HOLD", "confidence": 0.5},
        "E": {"action": "BUY", "confidence": 0.7},
    }


FINALS = {"B": "TRIM", "C": "ADD", "D": "TRIM", "E": "SELL_ALL"}  # A 不在 decisions＝不動


def _log(strategist: dict, allocator: dict | None = None) -> dict:
    events = [{"agent": "strategist", "output_summary": {"signal_analysis": strategist}}]
    if allocator is not None:
        events.append({"agent": "allocator", "output_summary": allocator})
    return {"events": events}


# CHK-01：買訊號落到不動（A）、減碼（B）、出清（E）算沒照做；加碼（C）照做；持有訊號減碼（D）不列
def test_buy_signal_conflicts_lists_not_followed_by_confidence():
    conflicts = cd.buy_signal_conflicts(_signals(), FINALS, UNIVERSE, ACTION_LABELS)

    assert conflicts["代號"].tolist() == ["A", "B", "E"]
    assert conflicts["最後動作"].tolist() == ["不動", "減碼", "出清"]


# CHK-02：交叉表——買 4 檔（不動 1、減碼 1、加碼 1、出清 1），持有 1 檔（減碼）
def test_signal_action_matrix_counts():
    matrix = cd.signal_action_matrix(_signals(), FINALS, ACTION_LABELS)

    assert matrix.index.tolist() == ["買", "持有"]
    assert matrix.loc["買"].sum() == 4 and matrix.loc["買", "加碼"] == 1
    assert matrix.loc["持有", "減碼"] == 1


# CHK-03：Strategist 訊號與半導體防禦從日誌讀；Allocator 被退件重跑時以最後一次為準
def test_signals_and_risk_off_read_from_last_agent_output():
    log = _log({"2412": {"action": "BUY", "confidence": 0.8, "reasoning": "x"}}, {"adjustment_history": {"semiconductor_risk_off_applied": False}})
    log["events"].append({"agent": "allocator", "output_summary": {"adjustment_history": {"semiconductor_risk_off_applied": True}}})

    assert cd.strategist_signals(log) == {"2412": {"action": "BUY", "confidence": 0.8}}
    assert cd.semiconductor_risk_off_active(log) is True
    assert cd.strategist_signals(None) == {} and cd.semiconductor_risk_off_active(None) is False


# CHK-04：防禦中＋積極＋淨買超 → 兩條；防禦沒啟動或姿態中性持平 → 沒有
def test_market_view_conflicts():
    aggressive = {"market_view": {"stance": "aggressive", "posture": {"net_exposure_intent": "increase"}}}
    neutral = {"market_view": {"stance": "neutral", "posture": {"net_exposure_intent": "hold"}}}

    assert len(cd.market_view_conflicts(aggressive, risk_off_active=True)) == 2
    assert cd.market_view_conflicts(aggressive, risk_off_active=False) == []
    assert cd.market_view_conflicts(neutral, risk_off_active=True) == []


# CHK-05：10/27 交易日，台玻法說 2025-11-20＝341 天（過舊），中華電 2026-10-13＝14 天
def test_earnings_call_freshness_uses_source_date():
    dplan = {
        "trade_date": "2026-10-27",
        "sources": [
            {"source_id": "S1", "content_as_of": "2026-10-13T00:00:00+08:00"},
            {"source_id": "S2", "content_as_of": "2025-11-20T00:00:00+08:00"},
        ],
        "observations": [
            {"topic": "earnings_call", "statement": "2412 中華電 法說會（2026-10-13）：…", "source_ref": ["S1"]},
            {"topic": "earnings_call", "statement": "1802 台玻 法說會（2025-11-20）：…", "source_ref": ["S2"]},
            {"topic": "stock", "statement": "1802：MA20…", "source_ref": ["S1"]},
        ],
    }

    table = cd.earnings_call_freshness(dplan, UNIVERSE)

    assert table["代號"].tolist() == ["1802", "2412"]
    assert table["距今天數"].tolist() == [341, 14]
    assert table["過舊"].tolist() == [True, False]


def _closes() -> pd.DataFrame:
    dates = pd.to_datetime(["2026-10-23", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30", "2026-11-02"])
    return pd.DataFrame({"X": [100.0, 102.0, 104.0, 103.0, 105.0, 110.0]}, index=dates)


# CHK-06：10/27 的訊號起點是 10/23 收盤 100；1 日後 102 → +2%，5 日後（11/02）110 → +10%
#         10/28 的訊號起點 102；1 日後 104 → +1.96%；5 日後資料不夠 → NaN
def test_attach_forward_returns_from_previous_close():
    rows = pd.DataFrame({"交易日": ["2026-10-27", "2026-10-28"], "代號": ["X", "X"], "訊號": ["BUY", "BUY"], "信心": [0.8, 0.9]})

    result = cd.attach_forward_returns(rows, _closes())

    assert result["1 日後"].tolist() == pytest.approx([0.02, 104 / 102 - 1])
    assert result["5 日後"].iloc[0] == pytest.approx(0.10)
    assert pd.isna(result["5 日後"].iloc[1])


# CHK-07：買 +2%、+4% → 平均 +3%、勝率 100%；賣 −1%、+1% → 平均 0、勝率 50%；順序買在前
def test_summarize_by_signal_mean_and_win_rate():
    rows = pd.DataFrame({
        "訊號": ["SELL", "BUY", "BUY", "SELL"],
        "1 日後": [0.0, 0.01, 0.01, 0.0],
        "5 日後": [-0.01, 0.02, 0.04, 0.01],
    })

    summary = cd.summarize_by_signal(rows)

    assert summary.index.tolist() == ["買", "賣"]
    assert summary.loc["買", "5 日後平均"] == pytest.approx(0.03)
    assert summary.loc["買", "5 日勝率"] == pytest.approx(1.0)
    assert summary.loc["賣", "5 日勝率"] == pytest.approx(0.5)


# CHK-08：3 筆買訊號信心 0.7／0.8／0.9 各一組；不足 3 筆回傳空表
def test_summarize_buy_confidence_buckets():
    rows = pd.DataFrame({"訊號": ["BUY"] * 3, "信心": [0.9, 0.7, 0.8], "1 日後": [0.0] * 3, "5 日後": [0.02, -0.01, 0.0]})

    buckets = cd.summarize_buy_confidence(rows)

    assert buckets.index.tolist() == ["低", "中", "高"]
    assert buckets["平均信心"].tolist() == pytest.approx([0.7, 0.8, 0.9])
    assert buckets["5 日後平均"].tolist() == pytest.approx([-0.01, 0.0, 0.02])
    assert cd.summarize_buy_confidence(rows.head(2)).empty


# CHK-09：週轉 30% 非建倉日、單股貼上限、矛盾 2 檔、研判矛盾 1 條、落後 0050、回撤較大 → 6 盞燈
def test_build_alerts_collects_every_rule():
    alerts = cd.build_alerts(
        turnover=0.30,
        is_build_day=False,
        hard_rule_rows=[{"項目": "單股上限", "估算值": "2609 10.01%", "通過": None}, {"項目": "持股檔數", "估算值": "25 檔", "通過": True}],
        conflict_count=2,
        view_conflicts=["半導體防禦啟動中，操作姿態卻是「積極」"],
        latest_comparison={"excess": -0.01, "our_drawdown": 0.05, "benchmark_drawdown": 0.03},
    )

    assert [a.where for a in alerts] == ["④ 週轉與成本", "② 下單後的部位", "⑤ 訊號 vs 最後動作", "⑥ 研判 vs 總經", "③ 淨值 vs 0050", "③ 淨值 vs 0050"]


# CHK-10：建倉日週轉高不提醒；週轉 25% 剛好在門檻不提醒；全部正常回傳空 list
def test_build_alerts_quiet_day():
    common = {"hard_rule_rows": [], "conflict_count": 0, "view_conflicts": [], "latest_comparison": None}

    assert cd.build_alerts(turnover=0.45, is_build_day=True, **common) == []
    assert cd.build_alerts(turnover=0.25, is_build_day=False, **common) == []
    assert cd.build_alerts(turnover=0.10, is_build_day=False, **{**common, "latest_comparison": {"excess": 0.01, "our_drawdown": 0.01, "benchmark_drawdown": 0.02}}) == []
