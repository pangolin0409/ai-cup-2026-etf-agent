"""對應 docs/archive/test_cases/03_allocator.txt 的測試案例（ALO-01 ~ ALO-19）。

2026-09-24 之後新增的測試（load_layer2_scores / calculate_layer2_score_weight）
接在檔案最後，不佔用 ALO 編號——修正基礎配置權重來源從舊版 historical_return
換成 stock_selection 的 Layer2 score_pct，見 agents/allocator/rules.py。
"""

from conftest import make_indicators, with_trade_limits

from config import settings
from agents.allocator import AllocatorAgent
from agents.allocator.orders import (
    _projected_cash,
    apply_no_trade_band,
    release_band_for_cash_bounds,
    allocate_shares_with_shared_pool,
    build_allocation_plan,
    calculate_target_shares,
    calculate_transaction_fee,
)
from agents.allocator.rules import calculate_base_allocation, calculate_layer2_score_weight
from agents.allocator.snapshot import BUY, HOLD, SELL, PortfolioSnapshot
from utils.data.selection_outputs import load_layer2_scores


# ALO-01: 基礎配置依報酬率高低分配資金
def test_alo01_base_allocation_proportional_to_return():
    weights = {"A": 100.0, "B": 50.0, "C": 50.0}
    result = calculate_base_allocation(weights, ["A", "B", "C"])
    assert result["A"] == 2 * result["B"]
    assert abs(sum(result.values()) - settings.TARGET_INVESTMENT_RATIO) < 1e-9


# ALO-02: 報酬率全部是負值或0時，不能除以0
def test_alo02_all_nonpositive_weights_falls_back_to_equal_split():
    weights = {"A": -5.0, "B": 0.0, "C": -1.0}
    result = calculate_base_allocation(weights, ["A", "B", "C"])
    equal_share = settings.TARGET_INVESTMENT_RATIO / 3
    assert all(abs(v - equal_share) < 1e-9 for v in result.values())


# ALO-03: 負報酬率的股票不會拿到負的資金配置
def test_alo03_negative_weight_gets_zero_not_negative():
    weights = {"A": 100.0, "B": -10.0}
    result = calculate_base_allocation(weights, ["A", "B"])
    assert result["B"] == 0.0


# ALO-04: ★ 整股交易：資金剛好夠買、剛好不夠買一張的邊界
def test_alo04_lot_rounding_boundary():
    account_value = 1_000_000.0
    price = 100.0
    lot_cost = price * settings.SHARES_PER_LOT  # 100,000
    exactly_one_lot = lot_cost / account_value
    just_under_one_lot = (lot_cost - 1) / account_value

    shares_exact = calculate_target_shares(exactly_one_lot, account_value, price)
    shares_under = calculate_target_shares(just_under_one_lot, account_value, price)

    assert shares_exact == settings.SHARES_PER_LOT
    assert shares_under == 0
    assert shares_exact % settings.SHARES_PER_LOT == 0


# ALO-05: 分配到的資金完全不夠買一張時
def test_alo05_insufficient_budget_for_one_lot_gives_zero_shares():
    shares = calculate_target_shares(0.001, 1_000_000.0, 5000.0)
    assert shares == 0


# ALO-06: ★ 股價異常（NaN或負值）不能讓系統當機
def test_alo06_bad_price_returns_zero_not_crash():
    nan_price = float("nan")
    assert calculate_target_shares(0.1, 1_000_000.0, nan_price) == 0
    assert calculate_target_shares(0.1, 1_000_000.0, -50.0) == 0
    assert calculate_target_shares(0.1, 1_000_000.0, 0.0) == 0


# ALO-07: 買進、賣出的手續費證交稅計算
def test_alo07_transaction_fee_buy_vs_sell():
    buy_fee = calculate_transaction_fee(BUY, 100_000.0)
    sell_fee = calculate_transaction_fee(SELL, 100_000.0)
    assert buy_fee == round(100_000.0 * settings.BROKERAGE_FEE_RATE, 10) or abs(
        buy_fee - 100_000.0 * settings.BROKERAGE_FEE_RATE
    ) < 1e-6
    assert sell_fee > buy_fee


# ALO-08: 純觀望（不買不賣）沒有交易成本
def test_alo08_hold_has_no_fee():
    assert calculate_transaction_fee(HOLD, 100_000.0) == 0.0


# ---------------------------------------------------------------
# ALO-15~19：build_allocation_plan() 怎麼用「目前持倉」算出實際交易
# ---------------------------------------------------------------


def _plan_for(allocation_pct, current_holdings, price=100.0, account_value=1_000_000.0, current_cash=500_000.0):
    # average_price 故意給不同於 order_sizing_close 的誘餌值（price*1.1）：target_shares
    # 要用 order_sizing_close 算，才不會又不小心退回用當日均價算股數。
    market_data = {
        "X": make_indicators(
            close=price, ma20=price, ma60=price, k=50, d=50, average_price=price * 1.1, order_sizing_close=price
        )
    }
    allocation_plan, summary = build_allocation_plan({"X": allocation_pct}, PortfolioSnapshot({}, current_holdings, market_data, account_value), current_cash, {})
    return allocation_plan.get("X"), summary


# ALO-15: 目標股數大於目前持股 -> 判定為買進
def test_alo15_target_above_current_is_buy():
    # 目標配置 20% -> 200,000元預算 -> 100元一股 -> 2000股 (2張)
    item, _ = _plan_for(0.20, {"X": {"shares": 1000, "avg_cost": 90.0, "holding_days": 1}})
    assert item["trade_action"] == BUY
    assert item["shares_to_trade"] == 1000  # 2000 目標 - 1000 目前


# ALO-16: 目標股數小於目前持股 -> 判定為賣出
def test_alo16_target_below_current_is_sell():
    item, _ = _plan_for(0.05, {"X": {"shares": 5000, "avg_cost": 90.0, "holding_days": 1}})
    # 目標配置 5% -> 50,000元預算 -> 500股 (0.5張 -> 捨去到0張)
    assert item["trade_action"] == SELL
    assert item["shares_to_trade"] == -5000


# ALO-17: 目標股數等於目前持股 -> 判定為觀望，沒有交易成本
def test_alo17_target_equals_current_is_hold_no_fee():
    # 目標配置 20% -> 2000股，目前剛好也是2000股
    item, _ = _plan_for(0.20, {"X": {"shares": 2000, "avg_cost": 90.0, "holding_days": 1}})
    assert item["trade_action"] == HOLD
    assert item["shares_to_trade"] == 0
    assert item["transaction_fee"] == 0.0


# ALO-18: 目前完全沒有這檔股票的持股紀錄，視為持有0股
def test_alo18_missing_holding_record_treated_as_zero_shares():
    item, _ = _plan_for(0.20, {})  # current_holdings 完全沒有 'X'
    assert item["current_holding"] == 0
    assert item["trade_action"] == BUY


# ALO-19: 候選股票查不到當天行情時，直接跳過不中斷
def test_alo19_missing_market_data_skips_without_crash():
    market_data = {}  # 'X' 查不到行情
    allocation_plan, summary = build_allocation_plan({"X": 0.20}, PortfolioSnapshot({}, {}, market_data, 1_000_000.0), 500_000.0, {})
    assert "X" not in allocation_plan
    assert summary["total_stocks"] == 0


# --- 2026-09-24 之後：load_layer2_scores / calculate_layer2_score_weight ---


def test_load_layer2_scores_reads_score_pct_from_csv(tmp_path, monkeypatch):
    csv_path = tmp_path / "layer2_candidates.csv"
    csv_path.write_text(
        "rank,code,name,score_pct\n1,2317,鴻海,55.0\n2,2303,聯電,100.0\n", encoding="utf-8-sig"
    )
    monkeypatch.setattr(settings, "LAYER2_CANDIDATES_PATH", csv_path)

    scores = load_layer2_scores()
    assert scores == {"2317": 55.0, "2303": 100.0}


def test_load_layer2_scores_missing_file_returns_empty_dict(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "LAYER2_CANDIDATES_PATH", tmp_path / "not_exists.csv")
    assert load_layer2_scores() == {}


def test_calculate_layer2_score_weight_converts_percent_to_fraction():
    layer2_scores = {"2317": 55.0, "2303": 100.0}
    assert calculate_layer2_score_weight("2317", layer2_scores) == 0.55


# --- 2026-09-29：AllocatorAgent 注入式 layer2_scores_loader（原為軌道二乾淨雙軌，現供測試注入） ---


def test_allocator_agent_default_loader_is_load_layer2_scores():
    """不注入時要維持正式流程，讀真實的layer2_candidates.csv，不能悄悄改行為。"""

    assert AllocatorAgent()._layer2_scores_loader is load_layer2_scores


def test_allocator_agent_uses_injected_layer2_scores_loader():
    """軌道二乾淨雙軌用：候選股來自自己重建的名單，不在今天真實
    layer2_candidates.csv裡也要能拿到分數，不會被配0%權重建不了倉
    （見 2026-09-29 的真實案例：第一天27檔候選只有15檔真的分配到股數）。
    """

    injected_scores = {"9999": 88.0}
    agent = AllocatorAgent(layer2_scores_loader=lambda: injected_scores)

    state = {
        "signal_analysis": {"9999": {"action": BUY, "confidence": 0.8}},
        "current_holdings": {},
        "market_data": {"9999": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100)},
        "account_value": 1_000_000.0,
        "current_cash": 1_000_000.0,
        "stock_details": {},
    }
    result = agent.run(with_trade_limits(state))
    assert result["allocation_plan"]["9999"]["final_allocation"] > 0


def test_calculate_layer2_score_weight_missing_code_defaults_to_zero():
    """孤兒持股（不在本次Layer2候選池裡）保守給0分，不給正面配置。"""

    assert calculate_layer2_score_weight("9999", layer2_scores={}) == 0.0


def test_layer2_score_weight_feeds_base_allocation_proportionally():
    """跟舊版historical_return的行為對比：現在權重來源改了，但calculate_base_
    allocation()本身的比例分配公式不變。
    """

    layer2_scores = {"A": 100.0, "B": 50.0, "C": 0.0}
    weights = {code: calculate_layer2_score_weight(code, layer2_scores) for code in layer2_scores}
    result = calculate_base_allocation(weights, ["A", "B", "C"])
    assert result["A"] == 2 * result["B"]
    assert result["C"] == 0.0


# --- 2026-09-25 之後：apply_active_share_feedback（精確反饋，取代整檔踢除） ---


# --- 2026-09-25 之後：apply_single_stock_overage_feedback（單股超限5天寬限期反饋） ---


# --- 2026-09-26 之後：apply_freed_cash_to_buy_signals（SELL釋出的錢第一輪就分給BUY/HOLD） ---


# --- 2026-09-25 之後：allocate_shares_with_shared_pool（高單價股票搶額度，不各自捨去成0） ---


def _priced(order_sizing_close: float) -> dict:
    return make_indicators(close=order_sizing_close, ma20=order_sizing_close, ma60=order_sizing_close, k=50, d=50, order_sizing_close=order_sizing_close)


def test_shared_pool_matches_independent_calc_when_budget_is_plentiful():
    """預算充足時，結果該跟舊版逐檔獨立計算一樣，不會因為改演算法就多買或少買。"""

    final_allocation = {"A": 0.05, "B": 0.03}
    market_data = {"A": _priced(100.0), "B": _priced(50.0)}
    account_value = 10_000_000.0

    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    assert result["A"] == calculate_target_shares(0.05, account_value, 100.0)
    assert result["B"] == calculate_target_shares(0.03, account_value, 50.0)


def test_shared_pool_rescues_expensive_stock_that_would_round_to_zero():
    """核心案例：3529力旺這種高單價股票，自己配置%換算捨去成0張，但共用資金池
    夠的話該借到1張，不是眼睜睜看它變成0。
    """

    # EXPENSIVE配置很薄（自己那份錢連1張都不夠），CHEAP配置夠大，池子裡有足夠
    # 的錢可以借給EXPENSIVE湊1張（2,730,000）。
    final_allocation = {"EXPENSIVE": 0.001, "CHEAP": 0.3}
    market_data = {"EXPENSIVE": _priced(2730.0), "CHEAP": _priced(50.0)}
    account_value = 10_000_000.0

    # 先確認舊版邏輯真的會把EXPENSIVE捨去成0（證明這個案例真的踩到bug）
    assert calculate_target_shares(0.001, account_value, 2730.0) == 0

    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    assert result["EXPENSIVE"] == 1000  # 借到1張
    assert result["CHEAP"] > 0  # 池子被EXPENSIVE借走一部分，但CHEAP還是有拿到股數


def test_shared_pool_processes_expensive_stocks_first():
    """三檔股票、預算只夠買最貴那檔1張——貴的該優先搶到，便宜的犧牲，不是反過來。"""

    final_allocation = {"EXPENSIVE": 0.5, "MID": 0.3, "CHEAP": 0.2}
    market_data = {
        "EXPENSIVE": _priced(1000.0),  # 1張=100萬
        "MID": _priced(500.0),
        "CHEAP": _priced(100.0),
    }
    account_value = 1_000_000.0  # 剛好只夠買1張最貴的

    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    assert result["EXPENSIVE"] == 1000
    assert result["MID"] == 0
    assert result["CHEAP"] == 0


def test_shared_pool_zero_allocation_stock_gets_no_shares_and_does_not_consume_pool():
    """配置%<=0（例如SELL訊號降到0）的股票不該搶額度，也不該意外拿到1張。"""

    final_allocation = {"SOLD": 0.0, "KEEP": 0.05}
    market_data = {"SOLD": _priced(100.0), "KEEP": _priced(100.0)}
    account_value = 10_000_000.0

    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    assert result["SOLD"] == 0


def test_shared_pool_missing_market_data_gives_zero_not_crash():
    final_allocation = {"NO_DATA": 0.05}
    result = allocate_shares_with_shared_pool(final_allocation, market_data={}, account_value=10_000_000.0)
    assert result["NO_DATA"] == 0


def test_shared_pool_invalid_price_gives_zero_not_crash():
    final_allocation = {"BAD_PRICE": 0.05}
    market_data = {"BAD_PRICE": _priced(0.0)}
    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value=10_000_000.0)
    assert result["BAD_PRICE"] == 0


def test_shared_pool_never_exceeds_total_intended_budget():
    """借額度給被捨去的股票，不代表整體花費會超過大家配置%加總起來的預算。"""

    final_allocation = {f"S{i}": 0.01 for i in range(20)}
    market_data = {f"S{i}": _priced(300.0) for i in range(20)}
    account_value = 10_000_000.0

    result = allocate_shares_with_shared_pool(final_allocation, market_data, account_value)
    total_spent = sum(shares * 300.0 for shares in result.values())
    total_intended_budget = sum(final_allocation.values()) * account_value
    assert total_spent <= total_intended_budget


# --- 半導體risk-off防禦機制（2026-10-04新增，見 agents/allocator/rules.py）---


def test_allocator_agent_applies_semiconductor_risk_off_adjustment_when_active():
    signal_analysis = {
        "2330": {"action": BUY, "confidence": 1.0, "position_action": {}},
        "2412": {"action": BUY, "confidence": 1.0, "position_action": {}},
        "2881": {"action": BUY, "confidence": 1.0, "position_action": {}},
    }
    market_data = {
        code: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)
        for code in ["2330", "2412", "2881"]
    }
    candidate_pool = [
        {"code": "2330", "name": "台積電", "sector": "半導體業"},
        {"code": "2412", "name": "中華電", "sector": "通信網路業"},
        {"code": "2881", "name": "富邦金", "sector": "金融保險"},
    ]
    layer2_scores = {"2330": 80.0, "2412": 10.0, "2881": 40.0}

    state = {
        "signal_analysis": signal_analysis,
        "current_holdings": {},
        "market_data": market_data,
        "account_value": 1_000_000_000.0,
        "current_cash": 1_000_000_000.0,
        "stock_details": {},
        "candidate_pool": candidate_pool,
        "semiconductor_risk_off": {"active": True},
    }

    agent = AllocatorAgent(layer2_scores_loader=lambda: layer2_scores)
    result = agent.run(with_trade_limits(state))

    assert result["adjustment_history"]["semiconductor_risk_off_applied"] is True
    assert result["allocation_plan"]["2412"]["final_allocation"] >= settings.TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT - 1e-4


def test_allocator_agent_skips_semiconductor_risk_off_adjustment_when_inactive():
    signal_analysis = {"2330": {"action": BUY, "confidence": 1.0, "position_action": {}}}
    market_data = {"2330": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)}

    state = {
        "signal_analysis": signal_analysis,
        "current_holdings": {},
        "market_data": market_data,
        "account_value": 1_000_000_000.0,
        "current_cash": 1_000_000_000.0,
        "stock_details": {},
        "semiconductor_risk_off": {"active": False},
    }

    agent = AllocatorAgent(layer2_scores_loader=lambda: {"2330": 80.0})
    result = agent.run(with_trade_limits(state))

    assert result["adjustment_history"]["semiconductor_risk_off_applied"] is False


def test_allocator_agent_defaults_to_inactive_when_risk_off_key_missing():
    """state裡完全沒有semiconductor_risk_off欄位（例如舊測試、舊快照）時，要安全
    退回「沒有觸發」，不能噴KeyError，也不該去碰state["candidate_pool"]（可能根本
    不存在）。
    """

    signal_analysis = {"2330": {"action": BUY, "confidence": 1.0, "position_action": {}}}
    market_data = {"2330": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50)}

    state = {
        "signal_analysis": signal_analysis,
        "current_holdings": {},
        "market_data": market_data,
        "account_value": 1_000_000_000.0,
        "current_cash": 1_000_000_000.0,
        "stock_details": {},
    }

    agent = AllocatorAgent(layer2_scores_loader=lambda: {"2330": 80.0})
    result = agent.run(with_trade_limits(state))

    assert result["adjustment_history"]["semiconductor_risk_off_applied"] is False


# --- 單日配置變動上限（2026-10-06新增，見 agents/allocator/rules.py）---


# --- 2026-10-12：容忍區間（NO_TRADE_BAND_PCT）＋每日調整上限（DPLAN_MAX_DAILY_CHANGES） ---


def _band_market_data(prices: dict[str, float]) -> dict:
    return {code: make_indicators(close=p, ma20=p, ma60=p, k=50, d=50, order_sizing_close=p) for code, p in prices.items()}


def test_no_trade_band_holds_small_adjustments_only():
    """淨值 1 億、容忍 1%＝100 萬：A 只差 5 張×100 元＝50 萬→不動；B 差 20 張＝200 萬→照做；
    新買 C、出清 D 不受容忍區間限制。"""

    from agents.allocator.orders import apply_no_trade_band

    holdings = {"A": {"shares": 50_000}, "B": {"shares": 50_000}, "D": {"shares": 10_000}}
    targets = {"A": 55_000, "B": 70_000, "C": 1_000, "D": 0}
    market_data = _band_market_data({"A": 100.0, "B": 100.0, "C": 100.0, "D": 100.0})

    adjusted, held = apply_no_trade_band(targets, PortfolioSnapshot({}, holdings, market_data, 100_000_000.0))

    assert held == ["A"]
    assert adjusted == {"A": 50_000, "B": 70_000, "C": 1_000, "D": 0}


def test_no_trade_band_never_blocks_sell_signal_or_over_limit_trim():
    """★ Strategist 賣出訊號、單股超過 10% 上限的減碼，差額再小都要照做。"""

    from agents.allocator.orders import apply_no_trade_band

    account_value = 100_000_000.0
    holdings = {"S": {"shares": 50_000}, "X": {"shares": 105_000}}  # X 市值 1,050 萬＝10.5%，超限
    targets = {"S": 46_000, "X": 100_000}  # 兩檔差額都只有 40～50 萬，小於容忍區間
    market_data = _band_market_data({"S": 100.0, "X": 100.0})

    adjusted, held = apply_no_trade_band(targets, PortfolioSnapshot({"S": {"action": "SELL"}}, holdings, market_data, account_value))

    assert held == []
    assert adjusted == targets


def test_cap_daily_changes_defers_lowest_priority_beyond_limit(monkeypatch):
    """★ 超過上限時，依「賣出訊號→出清→新買→加減碼（金額大優先）」保留，其餘維持原股數。"""

    from agents.allocator.orders import cap_daily_changes

    monkeypatch.setattr(settings, "DPLAN_MAX_DAILY_CHANGES", 3)
    holdings = {"SIG": {"shares": 2_000}, "OUT": {"shares": 1_000}, "BIG": {"shares": 10_000}, "SMALL": {"shares": 10_000}}
    targets = {"SIG": 0, "OUT": 0, "NEW": 1_000, "BIG": 20_000, "SMALL": 11_000}
    market_data = _band_market_data({code: 100.0 for code in targets})

    adjusted, deferred = cap_daily_changes(targets, PortfolioSnapshot({"SIG": {"action": "SELL"}}, holdings, market_data, 100_000_000.0))

    assert sorted(deferred) == ["BIG", "SMALL"]  # 3 個名額給 SIG、OUT、NEW，加減碼全部延後
    assert adjusted["SIG"] == 0 and adjusted["OUT"] == 0 and adjusted["NEW"] == 1_000
    assert adjusted["BIG"] == 10_000 and adjusted["SMALL"] == 10_000


def test_build_allocation_plan_records_actual_weight_and_reason_for_held_stock():
    """被容忍區間擋下的股票：不產生交易、配置比例改記實際持股權重、理由寫明原因（D-Plan 會引用）。"""

    market_data = {"A": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=100, order_sizing_close=100)}
    holdings = {"A": {"shares": 50_000, "avg_cost": 90.0, "holding_days": 3}}

    allocation_plan, summary = build_allocation_plan({"A": 0.054}, PortfolioSnapshot({}, holdings, market_data, 100_000_000.0), 12_000_000.0, {"A": {"reason": "原本理由"}})  # 現金在範圍內，才不會被 #36 P3 放回

    item = allocation_plan["A"]
    assert item["shares_to_trade"] == 0
    assert item["final_allocation"] == 0.05  # 5 萬股×100 元÷1 億，不是沒執行的 5.4%
    assert "容忍區間" in item["reasoning"]
    assert summary["no_trade_band_codes"] == ["A"]



# ALO-29: ★ #36 P3：多檔小額加碼都被容忍區間擋下、現金超過讓步線 → 放回加碼，現金回到 22.5% 以下
def test_alo29_band_releases_buys_when_cash_too_high():
    account_value = 1_000_000_000.0
    codes = [f"S{i:02d}" for i in range(21)]
    holdings = {code: {"shares": 35_000} for code in codes}  # 21 檔 × 3.5% = 73.5%，現金 26.5%
    solver_targets = {code: 41_000 for code in codes}  # 每檔只加 +0.6pp＝600 萬 < 1% 容忍區間
    snapshot = PortfolioSnapshot({}, holdings, _band_market_data({code: 1_000.0 for code in codes}), account_value)
    band_targets, held = apply_no_trade_band(solver_targets, snapshot)
    assert len(held) == 21  # 改前：全部被擋，現金停在 26.5%

    adjusted, still_held = release_band_for_cash_bounds(band_targets, solver_targets, held, snapshot, 0.265 * account_value)

    cash_ratio = _projected_cash(adjusted, snapshot, 0.265 * account_value) / account_value
    assert cash_ratio <= settings.CASH_RELAX_TRIGGER_RATIO
    assert 0 < len(still_held) < 21  # 回到範圍內就停，其餘照樣省手續費


# ALO-30: ★ 現金太少時只放回減碼，不會把被擋的加碼也放回來
def test_alo30_band_releases_only_trims_when_cash_too_low():
    account_value = 100_000_000.0
    holdings = {"T1": {"shares": 9_000}, "T2": {"shares": 9_000}, "B": {"shares": 5_000}}
    solver_targets = {"T1": 8_200, "T2": 8_200, "B": 5_500}  # 每檔差 50～80 萬，都 < 100 萬
    snapshot = PortfolioSnapshot({}, holdings, _band_market_data({"T1": 1_000.0, "T2": 1_000.0, "B": 1_000.0}), account_value)
    band_targets, held = apply_no_trade_band(solver_targets, snapshot)
    current_cash = 0.05 * account_value  # 低於安全水位下限

    adjusted, still_held = release_band_for_cash_bounds(band_targets, solver_targets, held, snapshot, current_cash)

    assert adjusted["T1"] == 8_200 and adjusted["T2"] == 8_200
    assert adjusted["B"] == 5_000 and still_held == ["B"]


# --- 2026-10-14：AllocationTrace 記錄每一步調整的原因（D-Plan 推論據此說明交易原因） ---


def test_allocation_trace_records_each_step_and_ignores_noise():
    from agents.allocator.trace import AllocationTrace

    trace = AllocationTrace()
    trace.record("selection_score", {"A": 0.05, "B": 0.03})
    trace.record("risk_off", {"A": 0.025, "B": 0.03 + 0.0001})  # B 變動 0.01%，低於門檻不記

    assert trace.adjustments["A"] == [
        {"reason": "selection_score", "delta": 0.05},
        {"reason": "risk_off", "delta": -0.025},
    ]
    assert trace.adjustments["B"] == [{"reason": "selection_score", "delta": 0.03}]


# ALO-28: ★ 沒持有的候補股，一般配置看不到（不給錢）；已持有的候補股照常有信號
def test_alo28_snapshot_hides_unheld_bench_stocks():
    state = {
        "signal_analysis": {code: {"action": BUY, "confidence": 0.8} for code in ("A", "B", "C")},
        "current_holdings": {"C": {"shares": 1000, "avg_cost": 100.0, "holding_days": 3}},
        "market_data": {},
        "account_value": 1_000_000.0,
        "bench_stocks": ["B", "C"],
    }

    snapshot = PortfolioSnapshot.from_state(state)

    assert set(snapshot.signal_analysis) == {"A", "C"}




def _run_with_ledger(signal_analysis: dict, holdings: dict, market_data: dict, layer2_scores: dict, cash: float) -> dict:
    account_value = cash + sum(h["shares"] * market_data[code]["order_sizing_close"] for code, h in holdings.items())
    state = {
        "signal_analysis": signal_analysis,
        "current_holdings": holdings,
        "market_data": market_data,
        "account_value": account_value,
        "current_cash": cash,
        "stock_details": {},
        "candidate_pool": [{"code": code, "sector": "測試"} for code in market_data],
        "semiconductor_risk_off": {"active": False},
    }
    return AllocatorAgent(layer2_scores_loader=lambda: layer2_scores).run(with_trade_limits(state))


# ALO-31: ★ 加碼留緩衝連跑 3 天：S00 偏好最高、每天 BUY，股價連漲
#   第 1 天加碼不超過 9%，隔天漲停也不破 10%；第 2 天漲到 9%～10% 之間不加不砍；第 3 天漲破 10% 才砍回上限
def test_alo31_buy_cap_buffer_across_rising_days():
    codes = [f"S{i:02d}" for i in range(12)]
    layer2_scores = {code: 10.0 for code in codes} | {"S00": 100.0}
    signal_analysis = {code: {"action": BUY, "confidence": 0.9, "position_action": {}} for code in codes}
    prices = {code: 100.0 for code in codes}
    holdings = {code: {"shares": 700_000, "avg_cost": 100.0, "holding_days": 5} for code in codes}  # 每檔 7%
    cash = 1_000_000_000.0 - 12 * 700_000 * 100.0

    def run_day() -> tuple[dict, float]:
        market_data = {code: make_indicators(close=p, ma20=p, ma60=p, k=50, d=50) for code, p in prices.items()}
        plan = _run_with_ledger(signal_analysis, holdings, market_data, layer2_scores, cash)["allocation_plan"]
        account_value = cash + sum(holdings[c]["shares"] * prices[c] for c in codes)
        return plan, account_value

    def settle(plan: dict) -> float:
        new_cash = cash - sum((plan[c]["target_shares"] - holdings[c]["shares"]) * prices[c] for c in codes)
        for c in codes:
            holdings[c]["shares"] = plan[c]["target_shares"]
        return new_cash

    plan, account_value = run_day()
    day1_shares = plan["S00"]["target_shares"]
    assert day1_shares > 700_000
    assert day1_shares * 100.0 / account_value <= 0.09 + 1e-9
    assert day1_shares * 110.0 / (account_value + day1_shares * 10.0) <= settings.OTHER_STOCK_ALLOCATION_LIMIT
    cash = settle(plan)

    prices["S00"] = 105.0  # 9% → 約 9.4%
    plan, account_value = run_day()
    assert 0.09 < day1_shares * 105.0 / account_value < settings.OTHER_STOCK_ALLOCATION_LIMIT
    assert plan["S00"]["target_shares"] == day1_shares
    cash = settle(plan)

    prices["S00"] = 115.0  # 漲破 10%
    plan, account_value = run_day()
    assert day1_shares * 115.0 / account_value > settings.OTHER_STOCK_ALLOCATION_LIMIT
    assert plan["S00"]["target_shares"] * 115.0 / account_value <= settings.OTHER_STOCK_ALLOCATION_LIMIT



# ALO-32: ★ 沒有 Layer2 分數的空手股（Stage2 候補、大跌日官方名單續補，#41）平常偏好仍是 0：
# 只有為守 20 檔讓步時才補最低偏好（見 solver），平常日的配置不因此改變
def test_alo32_unscored_unheld_preference_stays_zero_outside_count_fill():
    from agents.allocator.rules import build_preference

    signals = {code: {"confidence": 0.5} for code in ["A", "B", "NEW"]}
    preference = build_preference(["A", "B", "NEW"], ["A", "B", "NEW"], signals, {"A": 80.0, "B": 40.0}, set())

    assert preference["NEW"] == 0.0
