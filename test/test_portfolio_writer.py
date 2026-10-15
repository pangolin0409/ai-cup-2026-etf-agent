"""對應 docs/archive/test_cases/07_portfolio_writer.txt 的測試案例（PORT-01 ~ PORT-09），
PORT-10 起是 2026-10-12 拆成「寫 D-Plan／收盤後結算」兩段後新增的結算核心測試。"""

import pytest

from conftest import make_indicators

from utils.portfolio_writer import (
    compute_next_holdings,
    compute_cash_after_fills,
    build_executed_plan,
    settle_positions,
    roll_forward_portfolio,
    PortfolioAlreadyRolledForwardError,
    FALLBACK_TO_CASH,
)


def _plan(target_shares, current_holding=0):
    return {"target_shares": target_shares, "current_holding": current_holding}


# PORT-01: 全新建立一個部位（之前沒有持股）
def test_port01_new_position_uses_execution_price_as_cost():
    market_data = {"X": make_indicators(close=2460, ma20=2460, ma60=2460, k=50, d=50, average_price=2460)}
    allocation_plan = {"X": _plan(10000)}
    result = compute_next_holdings({}, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["shares"] == 10000
    assert result["X"]["avg_cost"] == 2460.0
    assert result["X"]["holding_days"] == 0


# PORT-02: 加碼既有部位，持有成本要用加權平均計算
def test_port02_adding_to_position_uses_weighted_average_cost():
    old_holdings = {"X": {"shares": 5000, "avg_cost": 2000.0, "holding_days": 3}}
    market_data = {"X": make_indicators(close=2460, ma20=2460, ma60=2460, k=50, d=50, average_price=2460)}
    allocation_plan = {"X": _plan(10000)}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT")
    expected_avg_cost = (5000 * 2000.0 + 5000 * 2460.0) / 10000
    assert abs(result["X"]["avg_cost"] - expected_avg_cost) < 1e-6
    assert result["X"]["holding_days"] == 4


# PORT-03: 部分賣出，持有成本不變
def test_port03_partial_sell_keeps_cost_basis():
    old_holdings = {"X": {"shares": 10000, "avg_cost": 2200.0, "holding_days": 5}}
    market_data = {"X": make_indicators(close=2460, ma20=2460, ma60=2460, k=50, d=50, average_price=2460)}
    allocation_plan = {"X": _plan(6000)}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["avg_cost"] == 2200.0
    assert result["X"]["shares"] == 6000
    assert result["X"]["holding_days"] == 6


# PORT-04: 全部賣光的股票，不該留在持倉清單裡
def test_port04_fully_sold_position_removed():
    old_holdings = {"X": {"shares": 6000, "avg_cost": 2200.0, "holding_days": 6}}
    market_data = {"X": make_indicators(close=2460, ma20=2460, ma60=2460, k=50, d=50, average_price=2460)}
    allocation_plan = {"X": _plan(0)}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT")
    assert "X" not in result


# PORT-05: 持有天數正確累加
def test_port05_holding_days_increments():
    old_holdings = {"X": {"shares": 1000, "avg_cost": 100.0, "holding_days": 5}}
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(1000)}  # 不變，純觀望
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["holding_days"] == 6


# PORT-06: 今天才新買的股票，持有天數從0開始，不是繼續累加
def test_port06_new_purchase_starts_at_zero_holding_days():
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(1000)}
    result = compute_next_holdings({}, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["holding_days"] == 0


# PORT-06b: 新進場的部位，position_tag一律從Full開始（2026-09-28新增）
def test_port06b_new_purchase_starts_with_full_position_tag():
    from agents.strategist import POSITION_TAG_FULL

    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(1000)}
    result = compute_next_holdings({}, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["position_tag"] == POSITION_TAG_FULL


# PORT-06c: 還在持有的部位，position_tag優先採用Strategist這一輪算出來的結果
def test_port06c_held_position_carries_strategist_position_tag():
    from agents.strategist import POSITION_TAG_FULL, POSITION_TAG_HALF_HOLD

    old_holdings = {"X": {"shares": 1000, "avg_cost": 100.0, "holding_days": 5, "position_tag": POSITION_TAG_FULL}}
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(500)}  # 超買賣掉一半
    signal_analysis = {"X": {"action": "SELL", "sell_type": "OVERBOUGHT", "position_tag": POSITION_TAG_HALF_HOLD}}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT", signal_analysis)
    assert result["X"]["position_tag"] == POSITION_TAG_HALF_HOLD


# PORT-06d: signal_analysis查不到這檔股票時，退回舊的position_tag（防呆，理論上不該發生）
def test_port06d_held_position_falls_back_to_old_position_tag_when_signal_missing():
    from agents.strategist import POSITION_TAG_HALF_HOLD

    old_holdings = {"X": {"shares": 1000, "avg_cost": 100.0, "holding_days": 5, "position_tag": POSITION_TAG_HALF_HOLD}}
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(1000)}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT", signal_analysis={})
    assert result["X"]["position_tag"] == POSITION_TAG_HALF_HOLD


# PORT-06e: 新進場的部位，breakout_seen一律從False開始（2026-09-28邊界案例修正）
def test_port06e_new_purchase_starts_with_breakout_seen_false():
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    allocation_plan = {"X": _plan(1000)}
    result = compute_next_holdings({}, allocation_plan, market_data, "ACCEPT")
    assert result["X"]["breakout_seen"] is False


# PORT-06f: 還在持有的部位，breakout_seen優先採用Strategist這一輪算出來的結果
# （持久化邏輯跟position_tag完全對稱，見PORT-06c）
def test_port06f_held_position_carries_strategist_breakout_seen():
    old_holdings = {"X": {"shares": 1000, "avg_cost": 100.0, "holding_days": 5, "breakout_seen": False}}
    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100, bb_pct_b=1.3)}
    allocation_plan = {"X": _plan(1000)}  # 今天站上通道但還沒跌回來，繼續持有
    signal_analysis = {"X": {"action": "HOLD", "breakout_seen": True}}
    result = compute_next_holdings(old_holdings, allocation_plan, market_data, "ACCEPT", signal_analysis)
    assert result["X"]["breakout_seen"] is True


# PORT-07: 全部平倉（降級為現金）時，要用當天成交均價正確結算
def test_port07_fallback_liquidation_uses_average_price_and_deducts_fees():
    old_holdings = {
        "A": {"shares": 10000, "avg_cost": 2200.0, "holding_days": 6},
        "B": {"shares": 50000, "avg_cost": 40.0, "holding_days": 2},
    }
    market_data = {
        "A": make_indicators(close=2500, ma20=2500, ma60=2500, k=50, d=50, average_price=2460.0),
        "B": make_indicators(close=46, ma20=46, ma60=46, k=50, d=50, average_price=45.0),
    }
    settlement_prices = {code: {"average_price": m["average_price"], "close": m["close"]} for code, m in market_data.items()}
    new_holdings, new_cash, _, unfilled = settle_positions(
        old_holdings, 1_000_000.0, {}, FALLBACK_TO_CASH, {}, settlement_prices
    )
    proceeds = 10000 * 2460.0 + 50000 * 45.0
    fees = proceeds * 0.004425  # 手續費0.1425% + 證交稅0.3%
    expected = 1_000_000.0 + proceeds - fees
    assert abs(new_cash - expected) < 1.0
    assert new_holdings == {}
    assert unfilled == []


# PORT-08: ★ 同一天不能重複回寫兩次
def test_port08_duplicate_rollover_for_same_date_is_blocked(tmp_path, monkeypatch):
    from config import settings

    portfolio_path = tmp_path / "current_portfolio.json"
    history_dir = tmp_path / "portfolio_history"
    monkeypatch.setattr(settings, "CURRENT_PORTFOLIO_PATH", portfolio_path)
    monkeypatch.setattr(settings, "PORTFOLIO_HISTORY_DIR", history_dir)

    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    final_state = {
        "date": "2026-09-18",
        "current_holdings": {},
        "current_cash": 1_000_000.0,
        "allocation_plan": {"X": _plan(1000)},
        "allocation_summary": {"final_cash": 900_000.0},
        "market_data": market_data,
        "final_decision": {"final_decision": {"status": "ACCEPT"}},
    }

    roll_forward_portfolio(final_state)  # 第一次：正常執行
    with pytest.raises(PortfolioAlreadyRolledForwardError):
        roll_forward_portfolio(final_state)  # 第二次：同一天，應該被擋下


# PORT-09: 加了強制覆蓋指令時，才能真的重跑同一天
def test_port09_force_flag_allows_rerun_same_date(tmp_path, monkeypatch):
    from config import settings

    portfolio_path = tmp_path / "current_portfolio.json"
    history_dir = tmp_path / "portfolio_history"
    monkeypatch.setattr(settings, "CURRENT_PORTFOLIO_PATH", portfolio_path)
    monkeypatch.setattr(settings, "PORTFOLIO_HISTORY_DIR", history_dir)

    market_data = {"X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)}
    final_state = {
        "date": "2026-09-18",
        "current_holdings": {},
        "current_cash": 1_000_000.0,
        "allocation_plan": {"X": _plan(1000)},
        "allocation_summary": {"final_cash": 900_000.0},
        "market_data": market_data,
        "final_decision": {"final_decision": {"status": "ACCEPT"}},
    }

    roll_forward_portfolio(final_state)
    roll_forward_portfolio(final_state, force=True)  # 不應該拋例外


def _prices(**by_code):
    """_prices(X=(均價, 收盤價))；均價給 None 代表 T 日無成交。"""

    return {code: {"average_price": avg, "close": close} for code, (avg, close) in by_code.items()}


# PORT-10: ★ 現金依實際成交計算：買進扣成交金額＋手續費，賣出加成交金額扣手續費＋證交稅
def test_port10_cash_after_fills_uses_average_price_and_fees():
    executed_plan = {
        "X": {"target_shares": 3000, "current_holding": 1000},  # 買 2000 股
        "Y": {"target_shares": 0, "current_holding": 5000},  # 賣 5000 股
    }
    new_cash = compute_cash_after_fills(1_000_000.0, executed_plan, {"X": 100.0, "Y": 50.0})

    buy_value, sell_value = 2000 * 100.0, 5000 * 50.0
    expected = 1_000_000.0 - buy_value - buy_value * 0.001425 + sell_value - sell_value * 0.004425
    assert abs(new_cash - expected) < 1e-6


# PORT-11: ★ T 日沒有成交均價（停牌／無成交）的委託視為未成交：股數、現金、position_tag 都不變
def test_port11_order_without_average_price_is_unfilled():
    from agents.strategist import POSITION_TAG_FULL, POSITION_TAG_HALF_HOLD

    old_holdings = {"X": {"shares": 2000, "avg_cost": 90.0, "holding_days": 3, "position_tag": POSITION_TAG_FULL}}
    allocation_plan = {"X": _plan(1000, current_holding=2000)}  # 想減碼一半
    signal_analysis = {"X": {"position_tag": POSITION_TAG_HALF_HOLD}}  # 假設減碼會成交才成立的標籤

    new_holdings, new_cash, new_account_value, unfilled = settle_positions(
        old_holdings, 500_000.0, allocation_plan, "ACCEPT", signal_analysis, _prices(X=(None, 95.0))
    )

    assert unfilled == ["X"]
    assert new_holdings["X"]["shares"] == 2000
    assert new_holdings["X"]["position_tag"] == POSITION_TAG_FULL
    assert new_cash == 500_000.0
    assert new_account_value == 500_000.0 + 2000 * 95.0


# PORT-12: ★ 舊持股沒出現在委託裡＝沒有委託，維持原股數（不能被當成賣光而從帳上消失）
def test_port12_holding_without_order_is_kept():
    old_holdings = {"X": {"shares": 1000, "avg_cost": 100.0, "holding_days": 2}}
    executed_plan, unfilled = build_executed_plan(old_holdings, {}, "ACCEPT", {"X": 100.0})

    assert executed_plan["X"] == {"target_shares": 1000, "current_holding": 1000}
    assert unfilled == []


# PORT-13: 淨值用 T 日收盤價，成交用 T 日均價，兩個價格不能混用
def test_port13_account_value_uses_close_not_average_price():
    allocation_plan = {"X": _plan(1000)}
    new_holdings, new_cash, new_account_value, _ = settle_positions(
        {}, 1_000_000.0, allocation_plan, "ACCEPT", {}, _prices(X=(100.0, 110.0))
    )

    assert new_holdings["X"]["avg_cost"] == 100.0
    assert abs(new_account_value - (new_cash + 1000 * 110.0)) < 1e-6
