"""layer2_filter.py 的測試：純函數、不連網路，涵蓋三因子的邊界情況跟同分遞補排序。"""

from layer2_filter import (
    calculate_ma60,
    calculate_return_20d_pct,
    calculate_volume_ratio_5d,
    compute_layer2_score,
    score_institutional_factor,
    score_momentum_factor,
    score_revenue_acceleration_factor,
    sort_key,
)


# --- calculate_ma60 / calculate_return_20d_pct / calculate_volume_ratio_5d ---


def test_calculate_ma60_needs_60_days():
    history = [{"close": 100.0} for _ in range(59)]
    assert calculate_ma60(history) is None
    history.append({"close": 100.0})
    assert calculate_ma60(history) == 100.0


def test_calculate_ma60_averages_last_60_closes():
    history = [{"close": float(i)} for i in range(1, 61)]  # 1..60
    assert calculate_ma60(history) == sum(range(1, 61)) / 60


def test_calculate_return_20d_pct_needs_21_days():
    history = [{"close": 100.0} for _ in range(20)]
    assert calculate_return_20d_pct(history) is None


def test_calculate_return_20d_pct_computes_correctly():
    history = [{"close": 100.0}] * 20 + [{"close": 110.0}]
    result = calculate_return_20d_pct(history)
    assert abs(result - 10.0) < 1e-6


def test_calculate_volume_ratio_5d_excludes_todays_volume_from_baseline():
    # 前5天量都是100萬，今天500萬 -> ratio應該是5.0，不是被今天自己拉高的均量
    history = [{"shares_traded": 1_000_000.0} for _ in range(5)] + [{"shares_traded": 5_000_000.0}]
    result = calculate_volume_ratio_5d(history)
    assert abs(result - 5.0) < 1e-6


def test_calculate_volume_ratio_5d_needs_6_days():
    history = [{"shares_traded": 1_000_000.0} for _ in range(5)]
    assert calculate_volume_ratio_5d(history) is None


# --- score_momentum_factor ---------------------------------------------------


def test_momentum_both_base_conditions_met_gives_20_points():
    result = score_momentum_factor(latest_close=110.0, ma60=100.0, return_20d_pct=5.0, volume_ratio_5d=1.0)
    assert result["base_passed"] is True
    assert result["volume_bonus"] is False
    assert result["score"] == 20


def test_momentum_base_and_volume_bonus_gives_40_points():
    result = score_momentum_factor(latest_close=110.0, ma60=100.0, return_20d_pct=5.0, volume_ratio_5d=1.5)
    assert result["volume_bonus"] is True
    assert result["score"] == 40


def test_momentum_only_price_above_ma60_still_zero():
    # 股價>60MA但20天報酬<=0，基礎門檻沒有「兩項都過」，整項（含量能加分）0分
    result = score_momentum_factor(latest_close=110.0, ma60=100.0, return_20d_pct=-1.0, volume_ratio_5d=2.0)
    assert result["base_passed"] is False
    assert result["score"] == 0


def test_momentum_only_return_positive_still_zero():
    # 20天報酬>0但股價<=60MA，同樣整項0分
    result = score_momentum_factor(latest_close=90.0, ma60=100.0, return_20d_pct=5.0, volume_ratio_5d=2.0)
    assert result["base_passed"] is False
    assert result["score"] == 0


def test_momentum_volume_ratio_exactly_threshold_no_bonus():
    # 條件是「> 1.2」，剛好等於1.2不算過
    result = score_momentum_factor(latest_close=110.0, ma60=100.0, return_20d_pct=5.0, volume_ratio_5d=1.2)
    assert result["volume_bonus"] is False
    assert result["score"] == 20


def test_momentum_missing_price_data_fails_safely():
    result = score_momentum_factor(latest_close=None, ma60=None, return_20d_pct=None, volume_ratio_5d=None)
    assert result["score"] == 0
    assert result["base_passed"] is False


# --- score_institutional_factor ----------------------------------------------


def test_institutional_high_buy_days_and_high_ratio_gives_30():
    result = score_institutional_factor(trust_buy_days_5d=3, foreign_trust_net_buy_ratio=0.12)
    assert result["days_score"] == 15
    assert result["ratio_score"] == 15
    assert result["score"] == 30


def test_institutional_low_buy_days_gives_5():
    result = score_institutional_factor(trust_buy_days_5d=1, foreign_trust_net_buy_ratio=0.0)
    assert result["days_score"] == 5
    assert result["score"] == 5


def test_institutional_mid_ratio_gives_5():
    result = score_institutional_factor(trust_buy_days_5d=0, foreign_trust_net_buy_ratio=0.07)
    assert result["ratio_score"] == 5


def test_institutional_zero_buy_days_and_low_ratio_gives_zero():
    result = score_institutional_factor(trust_buy_days_5d=0, foreign_trust_net_buy_ratio=0.02)
    assert result["score"] == 0


def test_institutional_missing_data_gives_zero_with_reason():
    # 上櫃股近5日法人資料還沒累積夠時的情況
    result = score_institutional_factor(trust_buy_days_5d=None, foreign_trust_net_buy_ratio=None)
    assert result["score"] == 0
    assert "reason" in result


# --- score_revenue_acceleration_factor ---------------------------------------


def test_revenue_acceleration_positive_gives_full_score():
    result = score_revenue_acceleration_factor(current_month_yoy_pct=20.0, last_month_yoy_pct=10.0)
    assert result["score"] == 30
    assert result["acceleration_pct"] == 10.0


def test_revenue_acceleration_zero_but_yoy_not_in_strong_range_gives_zero():
    # 條件是「> 0」，加速度剛好0不算過；當月YoY=3%不在10%~29%的「底子還沒轉壞」區間
    result = score_revenue_acceleration_factor(current_month_yoy_pct=3.0, last_month_yoy_pct=3.0)
    assert result["score"] == 0


def test_revenue_acceleration_negative_gives_zero():
    result = score_revenue_acceleration_factor(current_month_yoy_pct=5.0, last_month_yoy_pct=10.0)
    assert result["score"] == 0


def test_revenue_acceleration_missing_data_gives_zero():
    result = score_revenue_acceleration_factor(current_month_yoy_pct=None, last_month_yoy_pct=10.0)
    assert result["score"] == 0


def test_revenue_acceleration_not_accelerating_but_yoy_still_strong_gives_15():
    # 加速度<=0%，但當月YoY仍在10%~29%區間，底子還沒轉壞，給15分不是0分
    result = score_revenue_acceleration_factor(current_month_yoy_pct=20.0, last_month_yoy_pct=25.0)
    assert result["acceleration_pct"] == -5.0
    assert result["score"] == 15


def test_revenue_acceleration_still_strong_range_boundaries():
    # 邊界值：10%跟29%都算在區間內
    assert score_revenue_acceleration_factor(10.0, 10.0)["score"] == 15
    assert score_revenue_acceleration_factor(29.0, 29.0)["score"] == 15
    # 超出範圍：9.9%跟30%都不算
    assert score_revenue_acceleration_factor(9.9, 9.9)["score"] == 0
    assert score_revenue_acceleration_factor(30.0, 30.0)["score"] == 0


# --- compute_layer2_score（整合）---------------------------------------------


def test_compute_layer2_score_sums_three_factors():
    stock = {"code": "TEST", "name": "測試股", "market_type": "上市", "sector_main": "測試業"}
    result = compute_layer2_score(
        stock,
        latest_close=110.0,
        ma60=100.0,
        return_20d_pct=5.0,
        volume_ratio_5d=1.5,  # 動能 40
        trust_buy_days_5d=3,
        foreign_trust_net_buy_ratio=0.12,  # 法人 30
        trust_net_buy_shares_5d=500_000.0,
        current_month_yoy_pct=20.0,
        last_month_yoy_pct=10.0,  # 營收加速度 30
    )
    assert result["total_score"] == 100
    assert result["max_possible_score"] == 100  # 三項都有資料，滿分100
    assert result["score_pct"] == 100.0


def test_compute_layer2_score_missing_institutional_data_excludes_it_from_max():
    # 法人資料不足時，滿分應該是70（動能40+營收30），不是100，score_pct 用
    # 「有算到的項目」重算比例，不能因為缺資料就被當成拿了0/100分。
    stock = {"code": "TEST", "name": "測試股", "market_type": "上櫃", "sector_main": "測試業"}
    result = compute_layer2_score(
        stock,
        latest_close=110.0,
        ma60=100.0,
        return_20d_pct=5.0,
        volume_ratio_5d=1.5,  # 動能 40
        trust_buy_days_5d=None,
        foreign_trust_net_buy_ratio=None,  # 法人資料不足
        trust_net_buy_shares_5d=None,
        current_month_yoy_pct=20.0,
        last_month_yoy_pct=10.0,  # 營收加速度 30
    )
    assert result["total_score"] == 70
    assert result["max_possible_score"] == 70
    assert result["score_pct"] == 100.0  # 在能測量的70分裡拿了滿分


# --- sort_key（同分遞補排序）---------------------------------------------------


def _result(score_pct, yoy=None, trust_shares=None, return_20d=None):
    return {
        "score_pct": score_pct,
        "tiebreak_current_month_yoy_pct": yoy,
        "tiebreak_trust_net_buy_shares_5d": trust_shares,
        "tiebreak_return_20d_pct": return_20d,
    }


def test_sort_key_orders_by_score_pct_descending():
    a = _result(80)
    b = _result(60)
    assert sort_key(a) < sort_key(b)


def test_sort_key_tiebreak1_higher_abs_yoy_ranks_first():
    a = _result(80, yoy=-30.0)  # 絕對值30較高
    b = _result(80, yoy=10.0)
    assert sort_key(a) < sort_key(b)


def test_sort_key_tiebreak2_higher_trust_shares_ranks_first_when_yoy_tied():
    a = _result(80, yoy=10.0, trust_shares=1000.0)
    b = _result(80, yoy=10.0, trust_shares=500.0)
    assert sort_key(a) < sort_key(b)


def test_sort_key_tiebreak3_lower_return_20d_ranks_first_when_others_tied():
    a = _result(80, yoy=10.0, trust_shares=500.0, return_20d=2.0)
    b = _result(80, yoy=10.0, trust_shares=500.0, return_20d=8.0)
    assert sort_key(a) < sort_key(b)


def test_sort_key_missing_values_do_not_crash_and_rank_last_within_tier():
    complete = _result(80, yoy=10.0, trust_shares=500.0, return_20d=2.0)
    missing = _result(80, yoy=None, trust_shares=None, return_20d=None)
    ranked = sorted([missing, complete], key=sort_key)
    assert ranked[0] is complete  # 缺值的排後面
