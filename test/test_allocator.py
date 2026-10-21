"""對應 docs/archive/test_cases/03_allocator.txt 的測試案例（ALO-01 ~ ALO-19）。

2026-09-24 之後新增的測試（load_layer2_scores / calculate_layer2_score_weight）
接在檔案最後，不佔用 ALO 編號——修正基礎配置權重來源從舊版 historical_return
換成 stock_selection 的 Layer2 score_pct，見 agents/allocator/rules.py。
"""

from conftest import make_indicators

from config import settings
from agents.allocator import AllocatorAgent
from agents.allocator.feedback import (
    apply_active_share_feedback,
    apply_cash_feedback,
    apply_single_stock_overage_feedback,
    apply_stock_list_changes,
)
from agents.allocator.orders import (
    allocate_shares_with_shared_pool,
    build_allocation_plan,
    calculate_target_shares,
    calculate_transaction_fee,
)
from agents.allocator.rules import (
    apply_freed_cash_to_buy_signals,
    apply_semiconductor_risk_off_adjustment,
    apply_signal_adjustment,
    calculate_base_allocation,
    calculate_layer2_score_weight,
    enforce_allocation_caps,
)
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


# ALO-09: ★ 現金不足時，優先減碼配置比例最高的股票
def test_alo09_cash_shortage_trims_highest_allocation_first():
    allocation = {"A": 0.30, "B": 0.25, "C": 0.25, "D": 0.10}  # 現金只有 10%
    result = apply_cash_feedback(allocation, {"target": 0.15})  # 目標現金15%，投資85%
    assert abs(sum(result.values()) - 0.85) < 1e-6
    assert result["A"] < allocation["A"]  # 占比最高的被砍最多


# ALO-10: ★ 現金太多時，優先加碼配置比例最高的股票
def test_alo10_cash_excess_adds_to_highest_allocation_first():
    allocation = {f"code{i}": 0.03 for i in range(10)}  # 投資30%，現金70%
    result = apply_cash_feedback(allocation, {"target": 0.25})  # 目標現金25%，投資75%
    assert abs(sum(result.values()) - 0.75) < 1e-6
    assert all(v <= settings.OTHER_STOCK_ALLOCATION_LIMIT + 1e-9 for v in result.values())


# ALO-11: 加碼現金時不能超過單股持有上限
def test_alo11_cash_addition_respects_single_stock_cap():
    allocation = {"2330": 0.20, "OTHER": 0.02}
    result = apply_cash_feedback(allocation, {"target": 0.05})  # 需要大量加碼
    assert result["2330"] <= settings.TSMC_ALLOCATION_LIMIT + 1e-9
    assert result["OTHER"] <= settings.OTHER_STOCK_ALLOCATION_LIMIT + 1e-9


# ALO-12: 現金比例剛好在合理範圍內時，不用做任何調整
def test_alo12_no_gap_means_no_change():
    allocation = {"A": 0.5, "B": 0.375}  # 投資 87.5% = 現金 12.5% = CASH_SAFETY_TARGET_MID
    result = apply_cash_feedback(allocation, {"target": settings.CASH_SAFETY_TARGET_MID})
    assert result == allocation


# ALO-13: 單股配置上限：台積電25%，其他股票10%
def test_alo13_enforce_allocation_caps():
    allocation = {settings.TSMC_STOCK_CODE: 0.28, "OTHER": 0.12, "FINE": 0.05}
    result = enforce_allocation_caps(allocation)
    assert result[settings.TSMC_STOCK_CODE] == settings.TSMC_ALLOCATION_LIMIT
    assert result["OTHER"] == settings.OTHER_STOCK_ALLOCATION_LIMIT
    assert result["FINE"] == 0.05


# ALO-14: 賣出訊號用「目前持有的價值」當基準，不是理論目標配置
def test_alo14_sell_signal_uses_current_holding_value_as_base():
    allocation = {"X": 0.50}  # 理論目標配置很高（跟目前持股價值無關）
    signal_analysis = {"X": {"action": SELL, "position_action": {"sell_amount": 0.5}}}
    current_holdings = {"X": {"shares": 1000, "avg_cost": 90.0, "holding_days": 3}}
    # average_price 故意給一個不同的誘餌值（999）——這裡該用的是 order_sizing_close（100），
    # 用來確保沒有不小心又改回用當日均價算「目前持股占淨值比例」。
    market_data = {
        "X": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, average_price=999, order_sizing_close=100)
    }
    account_value = 1_000_000.0

    result = apply_signal_adjustment(allocation, PortfolioSnapshot(signal_analysis, current_holdings, market_data, account_value))
    # 目前持股價值占比 = 1000*100(order_sizing_close)/1,000,000 = 0.10，賣50% -> 剩 0.05
    assert abs(result["X"] - 0.05) < 1e-9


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


# ALO-20: ★ 移除股票要讓 target_shares 算得出 0，不能直接從配置消失
# （2026-09-21 真實 bug：直接 pop 掉的話，如果這檔還有真實持股，
# build_allocation_plan() 完全不會處理它，等於永遠賣不掉。）
def test_alo20_removed_held_stock_still_gets_sell_all_order():
    allocation = {"X": 0.20}
    adjusted = apply_stock_list_changes(allocation, [], ["X"])
    assert adjusted["X"] == 0.0  # 是歸零，不是被刪除的 key

    item, _ = _plan_for(adjusted["X"], {"X": {"shares": 3000, "avg_cost": 90.0, "holding_days": 2}})
    assert item is not None  # 一定要出現在 allocation_plan 裡，不能整檔消失
    assert item["trade_action"] == SELL
    assert item["target_shares"] == 0
    assert item["shares_to_trade"] == -3000  # 全部出清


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
    result = agent.run(state)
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


def test_apply_active_share_feedback_trims_overlap_codes_not_zeroes_them():
    allocation = {"A": 0.10, "B": 0.08, "C": 0.05}
    adjustment = {"overlap_codes": ["A", "B"]}
    result = apply_active_share_feedback(allocation, adjustment)
    assert result["A"] == 0.10 * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)
    assert result["B"] == 0.08 * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)
    assert result["A"] > 0  # 是降低，不是歸零
    assert result["C"] == 0.05  # 沒在overlap_codes裡的股票不受影響


def test_apply_active_share_feedback_ignores_code_not_in_allocation():
    """overlap_codes理論上都該在allocation裡，但防呆：查不到的代碼不該讓它崩潰。"""

    allocation = {"A": 0.10}
    adjustment = {"overlap_codes": ["A", "NOT_HELD"]}
    result = apply_active_share_feedback(allocation, adjustment)
    assert result == {"A": 0.10 * (1 - settings.ACTIVE_SHARE_TRIM_RATIO)}


def test_apply_active_share_feedback_empty_overlap_codes_is_noop():
    allocation = {"A": 0.10, "B": 0.08}
    result = apply_active_share_feedback(allocation, {"overlap_codes": []})
    assert result == allocation


# --- 2026-09-25 之後：apply_single_stock_overage_feedback（單股超限5天寬限期反饋） ---


def test_apply_single_stock_overage_feedback_trims_to_target_ratio_of_limit():
    allocation = {settings.TSMC_STOCK_CODE: 0.24, "2317": 0.09}
    adjustment = {"violating_codes": [settings.TSMC_STOCK_CODE, "2317"]}
    result = apply_single_stock_overage_feedback(allocation, adjustment)
    assert result[settings.TSMC_STOCK_CODE] == settings.TSMC_ALLOCATION_LIMIT * settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO
    assert result["2317"] == settings.OTHER_STOCK_ALLOCATION_LIMIT * settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO


def test_apply_single_stock_overage_feedback_does_not_raise_already_low_allocation():
    """目標權重本來就已經低於「上限x安全邊際」時，不該被拉高，只會降低不會加碼。"""

    allocation = {"2317": 0.02}
    result = apply_single_stock_overage_feedback(allocation, {"violating_codes": ["2317"]})
    assert result["2317"] == 0.02


def test_apply_single_stock_overage_feedback_ignores_code_not_in_allocation():
    allocation = {"2317": 0.09}
    result = apply_single_stock_overage_feedback(allocation, {"violating_codes": ["2317", "NOT_HELD"]})
    assert "NOT_HELD" not in result


def test_apply_single_stock_overage_feedback_empty_violating_codes_is_noop():
    allocation = {"2317": 0.09}
    result = apply_single_stock_overage_feedback(allocation, {"violating_codes": []})
    assert result == allocation


# --- 2026-09-26 之後：apply_freed_cash_to_buy_signals（SELL釋出的錢第一輪就分給BUY/HOLD） ---


def test_freed_cash_goes_to_buy_signal_stocks_first():
    pre_signal = {"SELL_A": 0.08, "BUY_A": 0.03}
    post_signal = {"SELL_A": 0.03, "BUY_A": 0.03}  # SELL_A被砍到0.03，釋出0.05
    signal_analysis = {"SELL_A": {"action": SELL}, "BUY_A": {"action": BUY}}
    result = apply_freed_cash_to_buy_signals(pre_signal, post_signal, PortfolioSnapshot(signal_analysis, {}, {}, 0.0))
    assert result["BUY_A"] == 0.03 + 0.05  # 全部釋出的錢都給了唯一一檔BUY（沒頂到10%上限）
    assert result["SELL_A"] == 0.03  # SELL那檔本身配置不變


def test_freed_cash_overflow_goes_to_held_hold_signal_stocks():
    """BUY股票頂到上限吃不完，剩下的要給HOLD訊號、且目前真的有持股的股票。"""

    pre_signal = {"SELL_A": 0.10, "BUY_A": 0.08, "HOLD_A": 0.02}
    post_signal = {"SELL_A": 0.0, "BUY_A": 0.08, "HOLD_A": 0.02}  # 釋出0.10
    signal_analysis = {
        "SELL_A": {"action": SELL},
        "BUY_A": {"action": BUY},
        "HOLD_A": {"action": HOLD},
    }
    current_holdings = {"HOLD_A": {"shares": 1000}}
    result = apply_freed_cash_to_buy_signals(pre_signal, post_signal, PortfolioSnapshot(signal_analysis, current_holdings, {}, 0.0))
    # BUY_A從0.08最多加到OTHER_STOCK_ALLOCATION_LIMIT(0.10)，只吃得下0.02
    assert result["BUY_A"] == settings.OTHER_STOCK_ALLOCATION_LIMIT
    # 剩下0.08給HOLD_A：0.02 + 0.08 = 0.10，也頂到上限
    assert result["HOLD_A"] == settings.OTHER_STOCK_ALLOCATION_LIMIT


def test_freed_cash_ignores_hold_signal_stock_not_actually_held():
    """HOLD訊號但目前根本沒有持股（理論上不該發生），不該被拿去塞錢。"""

    pre_signal = {"SELL_A": 0.10, "HOLD_A": 0.0}
    post_signal = {"SELL_A": 0.0, "HOLD_A": 0.0}
    signal_analysis = {"SELL_A": {"action": SELL}, "HOLD_A": {"action": HOLD}}
    result = apply_freed_cash_to_buy_signals(pre_signal, post_signal, PortfolioSnapshot(signal_analysis, {}, {}, 0.0))
    assert result["HOLD_A"] == 0.0  # 沒有BUY候選、HOLD_A沒有真持股，錢留著沒分出去


def test_freed_cash_never_reflows_into_the_sell_stock_itself():
    """被動減碼釋出的錢，不該又繞回同一檔SELL股票——那樣等於白減碼。"""

    pre_signal = {"SELL_A": 0.10}
    post_signal = {"SELL_A": 0.03}
    signal_analysis = {"SELL_A": {"action": SELL}}
    current_holdings = {"SELL_A": {"shares": 1000}}
    result = apply_freed_cash_to_buy_signals(pre_signal, post_signal, PortfolioSnapshot(signal_analysis, current_holdings, {}, 0.0))
    assert result["SELL_A"] == 0.03  # 沒有被加回去


def test_freed_cash_no_sell_signal_is_noop():
    pre_signal = {"BUY_A": 0.05}
    post_signal = {"BUY_A": 0.05}
    signal_analysis = {"BUY_A": {"action": BUY}}
    result = apply_freed_cash_to_buy_signals(pre_signal, post_signal, PortfolioSnapshot(signal_analysis, {}, {}, 0.0))
    assert result == post_signal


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


def test_semiconductor_risk_off_adjustment_cuts_semiconductor_and_floors_telecom():
    allocation = {"2330": 0.30, "2412": 0.0, "2881": 0.20}
    sector_by_code = {"2330": "半導體業", "2412": "通信網路業", "2881": "金融保險"}

    result = apply_semiconductor_risk_off_adjustment(allocation, sector_by_code)

    assert result["2330"] == allocation["2330"] * settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER
    # 電信三雄裡只有2412在allocation裡，保底額度5%全由它一檔拿走
    assert abs(result["2412"] - settings.TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT) < 1e-9
    # 半導體打五折釋出0.15，電信保底拿走0.05，剩下0.10按比例灌回唯一的非半導體/非電信持股
    assert abs(result["2881"] - 0.30) < 1e-9
    # 總配置量不變，只是重新分配，不是憑空增減資金
    assert abs(sum(result.values()) - sum(allocation.values())) < 1e-9


def test_semiconductor_risk_off_adjustment_ignores_whitelist_codes_not_in_allocation():
    """電信三雄裡沒被Selector換進selected_stocks的那幾檔，不該出現在allocation裡
    被意外加上配置——只處理allocation裡實際存在的代碼。
    """

    allocation = {"2330": 0.20, "2881": 0.10}
    sector_by_code = {"2330": "半導體業", "2881": "金融保險"}

    result = apply_semiconductor_risk_off_adjustment(allocation, sector_by_code)

    assert set(result.keys()) == {"2330", "2881"}
    assert "2412" not in result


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
    result = agent.run(state)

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
    result = agent.run(state)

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
    result = agent.run(state)

    assert result["adjustment_history"]["semiconductor_risk_off_applied"] is False


# --- 單日配置變動上限（2026-10-06新增，見 agents/allocator/rules.py）---


def test_daily_shift_cap_clamps_large_drop_for_non_sell_signal():
    """台積電案例：昨天實際配置15%，今天訊號翻盤變成理論上只該有3.8%（不是
    SELL訊號，只是HOLD），應該被卡在昨天-5%的下限，不能一天內跳到3.8%。
    """

    from agents.allocator.rules import MAX_DAILY_ALLOCATION_SHIFT_PCT, apply_daily_allocation_shift_cap

    allocation = {"2330": 0.038}
    signal_analysis = {"2330": {"action": HOLD}}
    current_holdings = {"2330": {"shares": 58000}}
    market_data = {"2330": make_indicators(close=2585, ma20=2585, ma60=2585, k=86.9, d=70, order_sizing_close=2585)}
    account_value = 1_014_928_371.0

    yesterday_allocation = 58000 * 2585 / account_value
    result = apply_daily_allocation_shift_cap(allocation, PortfolioSnapshot(signal_analysis, current_holdings, market_data, account_value))

    assert result["2330"] == yesterday_allocation - MAX_DAILY_ALLOCATION_SHIFT_PCT
    assert result["2330"] > allocation["2330"]  # 比理論目標(3.8%)高，確實被卡住了，不是直接掉到底


def test_daily_shift_cap_clamps_large_increase_for_non_sell_signal():
    from agents.allocator.rules import MAX_DAILY_ALLOCATION_SHIFT_PCT, apply_daily_allocation_shift_cap

    allocation = {"2330": 0.30}
    signal_analysis = {"2330": {"action": BUY}}
    current_holdings = {"2330": {"shares": 1000}}
    market_data = {"2330": make_indicators(close=100, ma20=100, ma60=100, k=50, d=50, order_sizing_close=100)}
    account_value = 1_000_000.0

    yesterday_allocation = 1000 * 100 / account_value
    result = apply_daily_allocation_shift_cap(allocation, PortfolioSnapshot(signal_analysis, current_holdings, market_data, account_value))

    assert result["2330"] == yesterday_allocation + MAX_DAILY_ALLOCATION_SHIFT_PCT
    assert result["2330"] < allocation["2330"]


def test_daily_shift_cap_skips_sell_signal_codes():
    """硬停損/超買/趨勢反轉這些SELL訊號，sell_amount已經是刻意算出來的目標，
    不該被這個防雜訊機制拖慢——即使跌幅遠超過上限，也要讓它完整執行。
    """

    from agents.allocator.rules import apply_daily_allocation_shift_cap

    allocation = {"2330": 0.0}  # 硬停損全賣
    signal_analysis = {"2330": {"action": SELL}}
    current_holdings = {"2330": {"shares": 58000}}
    market_data = {"2330": make_indicators(close=2585, ma20=2585, ma60=2585, k=50, d=50, order_sizing_close=2585)}
    account_value = 1_014_928_371.0

    result = apply_daily_allocation_shift_cap(allocation, PortfolioSnapshot(signal_analysis, current_holdings, market_data, account_value))
    assert result["2330"] == 0.0  # 完全不受上限影響，維持原樣


def test_daily_shift_cap_treats_brand_new_position_as_zero_baseline():
    """全新加入的股票（還沒有任何持股），昨天的基準視為0%，今天最多也只能
    配到MAX_DAILY_ALLOCATION_SHIFT_PCT，等於自動有「分批進場」的效果。
    """

    from agents.allocator.rules import MAX_DAILY_ALLOCATION_SHIFT_PCT, apply_daily_allocation_shift_cap

    allocation = {"2330": 0.25}
    signal_analysis = {"2330": {"action": BUY}}
    current_holdings = {}
    market_data = {"2330": make_indicators(close=2585, ma20=2585, ma60=2585, k=50, d=50, order_sizing_close=2585)}
    account_value = 1_000_000_000.0

    result = apply_daily_allocation_shift_cap(allocation, PortfolioSnapshot(signal_analysis, current_holdings, market_data, account_value))
    assert result["2330"] == MAX_DAILY_ALLOCATION_SHIFT_PCT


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

    allocation_plan, summary = build_allocation_plan({"A": 0.054}, PortfolioSnapshot({}, holdings, market_data, 100_000_000.0), 95_000_000.0, {"A": {"reason": "原本理由"}})

    item = allocation_plan["A"]
    assert item["shares_to_trade"] == 0
    assert item["final_allocation"] == 0.05  # 5 萬股×100 元÷1 億，不是沒執行的 5.4%
    assert "容忍區間" in item["reasoning"]
    assert summary["no_trade_band_codes"] == ["A"]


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



# ---------------------------------------------------------------------------
# HOLD 信號閘門（#6）：HOLD 不准加碼，空出來的錢依配置比例分給 BUY
# 共用情境：淨值 1,000、股價都是 5（order_sizing_close）
#   A：HOLD、持有 10 股 → 目前 5%
#   B：HOLD、沒持股     → 目前 0%
#   C：BUY、持有 8 股   → 目前 4%，可加到 min(10%, 4%+5%) = 9%
#   D：BUY、持有 4 股   → 目前 2%，可加到 min(10%, 2%+5%) = 7%
# ---------------------------------------------------------------------------

from agents.allocator.rules import apply_hold_signal_gate, cap_hold_signals_at_current
import pytest

GATE_ACCOUNT_VALUE = 1000
GATE_SIGNALS = {"A": {"action": HOLD}, "B": {"action": HOLD}, "C": {"action": BUY}, "D": {"action": BUY}}
GATE_HOLDINGS = {"A": {"shares": 10}, "C": {"shares": 8}, "D": {"shares": 4}}
GATE_MARKET_DATA = {code: {"order_sizing_close": 5.0} for code in "ABCD"}


def _gate(allocation, exempt_codes=frozenset(), ineligible_buy_codes=frozenset()):
    return apply_hold_signal_gate(allocation, PortfolioSnapshot(GATE_SIGNALS, GATE_HOLDINGS, GATE_MARKET_DATA, GATE_ACCOUNT_VALUE), exempt_codes=set(exempt_codes), ineligible_buy_codes=set(ineligible_buy_codes))


# ALO-21: HOLD 有持股 → 壓回目前權重；沒持股 → 0；可以減碼；BUY 不受影響
def test_alo21_hold_capped_at_current_weight():
    adjusted, surplus = cap_hold_signals_at_current({"A": 0.08, "B": 0.03, "C": 0.06}, PortfolioSnapshot(GATE_SIGNALS, GATE_HOLDINGS, GATE_MARKET_DATA, GATE_ACCOUNT_VALUE), set())
    assert adjusted["A"] == pytest.approx(0.05)  # 8% → 5%（目前持股）
    assert adjusted["B"] == 0.0  # 沒持股的 HOLD 不開新倉
    assert adjusted["C"] == 0.06  # BUY 不動
    assert surplus == pytest.approx(0.06)  # 3% + 3%

    reduced, surplus = cap_hold_signals_at_current({"A": 0.04}, PortfolioSnapshot(GATE_SIGNALS, GATE_HOLDINGS, GATE_MARKET_DATA, GATE_ACCOUNT_VALUE), set())
    assert reduced["A"] == 0.04 and surplus == 0.0  # 減碼照做


# ALO-22: 依比例分給 BUY：空出 3%（B），依 C:D = 6:3 → C +2%、D +1%
def test_alo22_pro_rata_splits_by_weight():
    result = _gate({"A": 0.05, "B": 0.03, "C": 0.06, "D": 0.03})
    assert result == pytest.approx({"A": 0.05, "B": 0.0, "C": 0.08, "D": 0.04})


# ALO-23: 依比例分到頂 → 多的再分給還有空間的；空出 6%：
#   第一輪 C 應得 4% 但只剩 3% 空間 → C 9%；D +2% → 5%；剩 1%
#   第二輪只剩 D → D +1% → 6%
def test_alo23_pro_rata_refills_after_cap():
    result = _gate({"A": 0.08, "B": 0.03, "C": 0.06, "D": 0.03})
    assert result == pytest.approx({"A": 0.05, "B": 0.0, "C": 0.09, "D": 0.06})


# ALO-24: BUY 都滿了，塞不下的留現金（C 9%、D 7% 已頂到單日上限）
def test_alo24_surplus_beyond_buy_room_stays_cash():
    result = _gate({"A": 0.08, "B": 0.03, "C": 0.09, "D": 0.07})
    assert result == pytest.approx({"A": 0.05, "B": 0.0, "C": 0.09, "D": 0.07})


# ALO-25: 合規補檔數加進來的 HOLD 不砍；半導體防禦期間的 BUY 不收錢
def test_alo25_exempt_and_ineligible_codes():
    result = _gate({"A": 0.05, "B": 0.03, "C": 0.06, "D": 0.03}, exempt_codes={"B"}, ineligible_buy_codes={"C"})
    assert result == pytest.approx({"A": 0.05, "B": 0.03, "C": 0.06, "D": 0.03})  # B 豁免 → 沒錢可分

    result = _gate({"A": 0.08, "B": 0.0, "C": 0.06, "D": 0.03}, ineligible_buy_codes={"C"})
    assert result == pytest.approx({"A": 0.05, "B": 0.0, "C": 0.06, "D": 0.06})  # 3% 只給 D


# ALO-26: 轉給 BUY 最多補到目標投資比例：目標 16%、閘門後合計 14% → 只分 2%（C:D = 6:3 → +4/3%、+2/3%）
def test_alo26_redistribution_capped_at_investment_target(monkeypatch):
    monkeypatch.setattr(settings, "TARGET_INVESTMENT_RATIO", 0.16)
    result = _gate({"A": 0.08, "B": 0.03, "C": 0.06, "D": 0.03})
    assert result == pytest.approx({"A": 0.05, "B": 0.0, "C": 0.06 + 0.02 * 2 / 3, "D": 0.03 + 0.02 / 3})


# ALO-27: 檔數只算配置 > 0 的股票：A、B 有配置、C 是 0% → 2 檔，下限 3 → 補 1 檔（C 也可以被補回）
def test_alo27_stock_count_ignores_zero_weight(monkeypatch):
    from agents.allocator.feedback import decide_stock_list_by_rules

    monkeypatch.setattr(settings, "SELECTOR_TARGET_MIN", 3)
    candidate_pool = [{"code": code, "sector": "金融"} for code in "ABCD"]
    market_data = {code: make_indicators(close=100, ma20=110, ma60=100, k=60, d=50) for code in "ABCD"}
    decision = decide_stock_list_by_rules({}, {"A": 0.1, "B": 0.1, "C": 0.0}, candidate_pool, market_data)
    assert len(decision["stocks_to_add"]) == 1
    assert decision["stocks_to_add"][0] in ("C", "D")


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


# ALO-29: ★ 補檔數順序：BUY 先於 HOLD（候補 BUY 排在主名單 HOLD 前面）→ 信心度 → 主名單先於候補；SELL 不補
def test_alo29_rank_reviewed_fill_codes():
    from agents.allocator.feedback import rank_reviewed_fill_codes

    state = {
        "selected_stocks": ["M1", "M2", "M3", "M4"],
        "bench_stocks": ["B1", "B2"],
        "signal_analysis": {
            "M1": {"action": HOLD, "confidence": 0.6},
            "M2": {"action": HOLD, "confidence": 0.4},
            "M3": {"action": SELL, "confidence": 0.9},
            "M4": {"action": HOLD, "confidence": 0.5},
            "B1": {"action": BUY, "confidence": 0.5},
            "B2": {"action": HOLD, "confidence": 0.5},
        },
    }

    assert rank_reviewed_fill_codes(state) == ["B1", "M1", "M4", "B2", "M2"]


# ALO-30: ★ 補檔數先補上游審過的；不夠才回候選池，候選池那輪要過安全閥、不碰審過的（含 SELL）與防禦期半導體
def test_alo30_stock_count_prefers_reviewed_then_safe_pool(monkeypatch):
    from agents.allocator.feedback import decide_stock_list_by_rules

    monkeypatch.setattr(settings, "SELECTOR_TARGET_MIN", 4)
    strong = make_indicators(close=100, ma20=120, ma60=100, k=80, d=50)
    overbought = make_indicators(close=100, ma20=130, ma60=100, k=95, d=50, k_90_percentile=90)
    market_data = {"A": strong, "R1": strong, "SEMI": strong, "SOLD": strong, "P_OK": strong, "P_HOT": overbought}
    candidate_pool = [{"code": code, "sector": "產業"} for code in market_data]

    decision = decide_stock_list_by_rules(
        {}, {"A": 0.1}, candidate_pool, market_data,
        reviewed_codes=["SEMI", "R1"], ineligible_codes={"SEMI"}, already_reviewed={"R1", "SEMI", "SOLD"},
    )

    assert decision["stocks_to_add"] == ["R1", "P_OK"]  # SEMI 防禦期不補、SOLD 是 SELL 不能從候選池繞回、P_HOT 超買
