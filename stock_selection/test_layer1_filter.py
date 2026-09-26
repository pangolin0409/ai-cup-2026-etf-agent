"""layer1_filter.py 的測試：純函數、不連網路，涵蓋六個條件的邊界情況。"""

from layer1_filter import (
    check_eps_trailing_4q,
    check_margin_to_market_cap,
    check_no_consecutive_losses,
    check_no_limit_down,
    check_revenue_yoy,
    check_volume,
    evaluate_layer1,
)


# --- check_volume ---------------------------------------------------------


def test_volume_normal_price_boundary():
    # 股價 <= 500元，門檻是 >1000張；剛好1000張不算過（要「大於」不是「大於等於」）
    assert check_volume(1000 * 1000, 100.0)["passed"] is False
    assert check_volume(1001 * 1000, 100.0)["passed"] is True


def test_volume_high_price_lower_threshold():
    # 股價 > 500元，門檻降為 >300張
    assert check_volume(300 * 1000, 600.0)["passed"] is False
    assert check_volume(301 * 1000, 600.0)["passed"] is True


def test_volume_missing_data_fails_not_passes():
    result = check_volume(None, 100.0)
    assert result["passed"] is False
    assert "reason" in result


# --- check_eps_trailing_4q -------------------------------------------------


def test_eps_trailing_4q_positive_sum_passes():
    assert check_eps_trailing_4q([1.0, 2.0, -0.5, 0.5])["passed"] is True


def test_eps_trailing_4q_exactly_zero_fails():
    # 條件是「> 0」，剛好等於0不算過
    assert check_eps_trailing_4q([1.0, -1.0, 1.0, -1.0])["passed"] is False


def test_eps_trailing_4q_missing_quarter_fails_with_reason():
    result = check_eps_trailing_4q([1.0, None, 1.0, 1.0])
    assert result["passed"] is False
    assert result["value"] is None


def test_eps_trailing_4q_fewer_than_4_quarters_fails():
    result = check_eps_trailing_4q([1.0, 1.0])
    assert result["passed"] is False


# --- check_revenue_yoy ------------------------------------------------------


def test_revenue_yoy_positive_single_month_passes():
    # 一般產業（不在豁免/累計清單）用單月YoY
    assert check_revenue_yoy("電腦週邊業", 0.01, None)["passed"] is True


def test_revenue_yoy_zero_fails():
    assert check_revenue_yoy("電腦週邊業", 0.0, None)["passed"] is False


def test_revenue_yoy_missing_fails():
    result = check_revenue_yoy("電腦週邊業", None, None)
    assert result["passed"] is False


def test_revenue_yoy_exempt_sector_always_passes():
    # 金融保險/生技醫療豁免，不看營收數字，兩個YoY都缺也一樣過
    result = check_revenue_yoy("金融保險", None, None)
    assert result["passed"] is True
    assert result["basis"] == "exempt"


def test_revenue_yoy_cumulative_sector_uses_cumulative_value():
    # 景氣循環股用累計YoY，單月YoY是負的也不影響判斷
    result = check_revenue_yoy("鋼鐵工業", -20.0, 5.0)
    assert result["passed"] is True
    assert result["basis"] == "cumulative"
    assert result["value"] == 5.0


def test_revenue_yoy_cumulative_sector_missing_cumulative_fails():
    result = check_revenue_yoy("航運業", 5.0, None)
    assert result["passed"] is False
    assert result["basis"] == "cumulative"


# --- check_margin_to_market_cap --------------------------------------------


def test_margin_to_market_cap_within_limit_passes():
    # 融資餘額 40張 x 1000股 x 100元 = 400萬；市值 1億 -> 比例 4% <= 5%
    result = check_margin_to_market_cap(40.0, 100.0, 100_000_000.0)
    assert result["passed"] is True
    assert abs(result["value"] - 0.04) < 1e-6


def test_margin_to_market_cap_over_limit_fails():
    # 融資餘額 60張 x 1000股 x 100元 = 600萬；市值 1億 -> 比例 6% > 5%
    result = check_margin_to_market_cap(60.0, 100.0, 100_000_000.0)
    assert result["passed"] is False


def test_margin_to_market_cap_missing_market_cap_fails():
    result = check_margin_to_market_cap(100.0, 100.0, None)
    assert result["passed"] is False


# --- check_no_consecutive_losses -------------------------------------------


def test_no_consecutive_losses_two_quarters_passes():
    # 允許最多連虧2季，未達3季門檻
    result = check_no_consecutive_losses([-1.0, -1.0, 1.0, 1.0])
    assert result["value"] == 2
    assert result["passed"] is True


def test_no_consecutive_losses_three_quarters_fails():
    result = check_no_consecutive_losses([-1.0, -1.0, -1.0, 1.0])
    assert result["value"] == 3
    assert result["passed"] is False


def test_no_consecutive_losses_gap_does_not_bridge_streaks():
    # 缺值視為中斷，不能把中斷前後的虧損季數接成同一段
    result = check_no_consecutive_losses([-1.0, -1.0, None, -1.0, -1.0])
    assert result["value"] == 2  # 不是4
    assert result["passed"] is True


# --- check_no_limit_down -----------------------------------------------------


def test_no_limit_down_normal_days_passes():
    history = [{"close": 100.0}, {"close": 98.0}, {"close": 99.0}]
    assert check_no_limit_down(history)["passed"] is True


def test_no_limit_down_hit_fails():
    history = [{"close": 100.0}, {"close": 89.0}]  # -11%，跌停
    result = check_no_limit_down(history)
    assert result["passed"] is False
    assert result["value"] is True


def test_no_limit_down_boundary_tolerance():
    history = [{"close": 100.0}, {"close": 90.1}]  # -9.9%，剛好卡在容差門檻
    result = check_no_limit_down(history)
    assert result["passed"] is False


def test_no_limit_down_insufficient_history_fails():
    result = check_no_limit_down([{"close": 100.0}])
    assert result["passed"] is False


# --- evaluate_layer1（整合）--------------------------------------------------


def test_evaluate_layer1_all_pass():
    stock = {"code": "TEST", "name": "測試股", "market_type": "上市", "sector_main": "測試業"}
    monthly_revenue = {"yoy_pct": 5.0}
    margin_balance_lots = 50.0
    daily_history = [{"close": 100.0, "shares_traded": 1_500_000.0}] * 10
    fundamentals = {"market_cap": 1_000_000_000.0, "quarterly_eps": [1.0, 1.0, 1.0, 1.0]}

    result = evaluate_layer1(stock, monthly_revenue, margin_balance_lots, daily_history, fundamentals)
    assert result["passed"] is True
    assert all(c["passed"] for c in result["checks"].values())


def test_evaluate_layer1_one_failing_check_fails_overall():
    stock = {"code": "TEST", "name": "測試股", "market_type": "上市", "sector_main": "測試業"}
    monthly_revenue = {"yoy_pct": -5.0}  # 這項會不過
    margin_balance_lots = 50.0
    daily_history = [{"close": 100.0, "shares_traded": 1_500_000.0}] * 10
    fundamentals = {"market_cap": 1_000_000_000.0, "quarterly_eps": [1.0, 1.0, 1.0, 1.0]}

    result = evaluate_layer1(stock, monthly_revenue, margin_balance_lots, daily_history, fundamentals)
    assert result["passed"] is False
    assert result["checks"]["revenue_yoy"]["passed"] is False
