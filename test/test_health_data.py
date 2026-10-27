"""儀表板「D-Plan 體檢」分頁的計算（dashboard/health_data.py）：每條公式都用手算值比對。"""

import json
import math

import pandas as pd
import pytest

from config import settings
from dashboard import health_data as hd

UNIVERSE = {
    "2330": {"sector": "半導體業"},
    "2303": {"sector": "半導體業"},
    "2881": {"sector": "金融保險"},
    "1101": {"sector": "水泥工業"},
}


def _record() -> dict:
    """持有 1101 1 張（成本 50、持有 4 天）、2881 2 張（持有 10 天）；出清 1101、買 2303 半張。"""

    return {
        "portfolio_date": "2026-10-23",
        "current_cash": 100_000.0,
        "current_holdings": {
            "1101": {"shares": 1000, "avg_cost": 50.0, "holding_days": 4},
            "2881": {"shares": 2000, "avg_cost": 20.0, "holding_days": 10},
        },
        "reference_closes": {"1101": 60.0, "2303": 100.0, "2881": 20.0},
        "orders": [
            {"ticker": "2303", "side": "BUY", "shares": 500},
            {"ticker": "1101", "side": "SELL", "shares": 1000},
        ],
    }


# HLT-01：買 2303 500×100＝50,000；賣 1101 1000×60＝60,000；下單前淨值 100,000＋60,000＋40,000＝200,000
def test_summarize_trades_matches_hand_calculation():
    trades = hd.summarize_trades(_record())

    assert trades.nav_before == pytest.approx(200_000)
    assert trades.buy_amount == pytest.approx(50_000)
    assert trades.sell_amount == pytest.approx(60_000)
    assert trades.fee == pytest.approx(110_000 * 0.001425)  # 156.75
    assert trades.tax == pytest.approx(60_000 * 0.003)  # 180
    assert trades.turnover == pytest.approx(110_000 / 2 / 200_000)  # 27.5%


# HLT-02：出清的 1101 不留在部位；現金 100,000 − 50,000 ＋ 60,000 − 336.75 ＝ 109,663.25
def test_post_trade_position_drops_sold_out_and_deducts_cost():
    position = hd.post_trade_position(_record())

    nav_after = 109_663.25 + 50_000 + 40_000
    assert set(position["weights"]) == {"2303", "2881"}
    assert position["nav"] == pytest.approx(nav_after)
    assert position["weights"]["2303"] == pytest.approx(50_000 / nav_after)
    assert position["cash_ratio"] == pytest.approx(109_663.25 / nav_after)


# HLT-03：平均留倉 (4＋10)÷2＝7 天；出清的只有 1101，持有 4 天
def test_holding_day_stats_average_and_sold_out():
    stats = hd.holding_day_stats(_record())

    assert stats == {"average_days": 7.0, "sold_out_average_days": 4.0, "sold_out_count": 1}


# HLT-04：減碼沒賣光不算出清；沒有持股時平均留倉是 None
def test_holding_day_stats_ignores_partial_sell_and_empty_book():
    record = _record()
    record["orders"] = [{"ticker": "2881", "side": "SELL", "shares": 1000}]
    assert hd.holding_day_stats(record)["sold_out_count"] == 0
    assert hd.holding_day_stats({"current_holdings": {}, "orders": []})["average_days"] is None


# HLT-05：前 5 大＝0.2＋0.1＋0.1＋0.05；有效檔數＝1 ÷ (0.04＋0.01＋0.01＋0.0025)＝16；2330 上限 25%
def test_concentration_top_n_effective_count_and_sector():
    weights = {"2330": 0.2, "2303": 0.1, "2881": 0.1, "1101": 0.05}

    stats = hd.concentration(weights, UNIVERSE)

    assert stats["top_n_weight"] == pytest.approx(0.45)
    assert stats["top_stock"] == ("2330", 0.2, settings.TSMC_ALLOCATION_LIMIT)
    assert stats["top_sector"] == ("半導體業", pytest.approx(0.3))
    assert stats["effective_count"] == pytest.approx(16.0)


# HLT-06：1 檔、現金 68.7%、2303 權重 31% 超過 10% —— 三條硬規則都不過
def test_hard_rule_checks_flag_count_cash_and_single_stock():
    position = {"weights": {"2303": 0.31}, "cash_ratio": 0.687, "nav": 1.0}

    checks = {row["項目"]: row for row in hd.hard_rule_checks(position)}

    assert not checks["持股檔數"]["通過"]
    assert not checks["現金比例"]["通過"]
    assert not checks["單股上限"]["通過"] and "2303 31.00%" in checks["單股上限"]["估算值"]


# HLT-07：2330 可以到 25%，24% 不算超限
def test_hard_rule_checks_allow_tsmc_up_to_its_own_limit():
    weights = {"2330": 0.24, **{f"{1000 + i}": 0.03 for i in range(24)}}
    position = {"weights": weights, "cash_ratio": 0.04, "nav": 1.0}

    assert all(row["通過"] for row in hd.hard_rule_checks(position))


# HLT-08：淨值 1.1、0.99 → 最大回撤 1 − 0.99 ÷ 1.1 ＝ 10%；只有 2 個日報酬，波動度樣本不足
def test_risk_stats_drawdown_and_insufficient_sample():
    stats = hd.risk_stats(pd.Series([0.10, -0.01]))

    assert stats["max_drawdown"] == pytest.approx(0.10)
    assert stats["volatility"] is None and stats["return_to_volatility"] is None


# HLT-09：日報酬 +10%、−10% 交替 5 天。平均 0.02；樣本變異數 (3×0.08²＋2×0.12²)÷4＝0.012
def test_risk_stats_volatility_matches_hand_calculation():
    wealth = [1.1, 0.99, 1.089, 0.9801, 1.07811]
    stats = hd.risk_stats(pd.Series([w - 1 for w in wealth]))

    volatility = math.sqrt(0.012) * math.sqrt(252)  # ≈ 173.9%
    assert stats["volatility"] == pytest.approx(volatility)
    assert stats["return_to_volatility"] == pytest.approx(0.02 * 252 / volatility)
    assert stats["max_drawdown"] == pytest.approx(1 - 0.9801 / 1.1)  # 高點 1.1 之後沒再創高


# HLT-10：0050 起跑點是第一個結算日前一個收盤 100；10/27 102 → +2%，10/28 101 → +1%
def test_compare_with_benchmark_uses_previous_close_as_base():
    nav = pd.DataFrame({"date": pd.to_datetime(["2026-10-27", "2026-10-28"]), "cumulative_return": [0.01, 0.03]})
    closes = pd.Series([100.0, 102.0, 101.0], index=pd.to_datetime(["2026-10-23", "2026-10-27", "2026-10-28"]))

    comparison = hd.compare_with_benchmark(nav, closes)

    assert comparison["0050"].tolist() == pytest.approx([0.02, 0.01])
    assert comparison["超額報酬"].tolist() == pytest.approx([-0.01, 0.02])


# HLT-11：0050 沒有起跑點以前的收盤價就整欄留空，不拿第一天當基準
def test_compare_with_benchmark_without_base_close_leaves_nan():
    nav = pd.DataFrame({"date": pd.to_datetime(["2026-10-27"]), "cumulative_return": [0.01]})

    comparison = hd.compare_with_benchmark(nav, pd.Series([102.0], index=pd.to_datetime(["2026-10-27"])))

    assert comparison["0050"].isna().all()


# HLT-12：正式模式只列正賽開始日之後的計畫；累計成本逐日加總
def test_list_plan_records_filters_official_and_history_accumulates(tmp_path):
    for trade_date in ("2026-09-01", "2026-12-01", "2026-12-02"):
        (tmp_path / f"plan_{trade_date}.json").write_text(json.dumps(_record()), encoding="utf-8")

    records = hd.list_plan_records(tmp_path, official_only=True)
    history = hd.build_trade_history(records)

    assert list(records) == ["2026-12-01", "2026-12-02"]
    assert history["累計成本"].tolist() == pytest.approx([336.75, 673.5])
    assert hd.list_plan_records(tmp_path / "missing", official_only=False) == {}


# HLT-13：2609 估 10.008%（2026-10-21 練習實例，主辦方判 0 違規）標貼上限 None；10.2% 才是違規
def test_hard_rule_checks_single_stock_near_limit_is_warning_not_violation():
    near = {row["項目"]: row for row in hd.hard_rule_checks({"weights": {"2609": 0.10008}, "cash_ratio": 0.1, "nav": 1.0})}
    over = {row["項目"]: row for row in hd.hard_rule_checks({"weights": {"2609": 0.102}, "cash_ratio": 0.1, "nav": 1.0})}

    assert near["單股上限"]["通過"] is None
    assert over["單股上限"]["通過"] is False
