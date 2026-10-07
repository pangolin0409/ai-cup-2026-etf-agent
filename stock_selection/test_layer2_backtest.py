"""layer2_backtest.py 的測試：目前只有 _available_revenue_month()，2026-09-29
修正off-by-one bug後補上（見該函式的修正說明）——月營收公告的是上個月的
數字，這個純函數本身很適合鎖住回歸，其他大部分函式都依賴真實網路資料，
不適合寫成離線單元測試。"""

from layer2_backtest import _available_revenue_month

from datetime import date


def test_available_revenue_month_day_after_safety_threshold_goes_back_one_month():
    # 9/21（day=21>=12）：8月營收已公告（約9/10公告），該回推1個月
    assert _available_revenue_month(date(2026, 9, 21)) == (115, 8)


def test_available_revenue_month_exactly_at_safety_threshold_goes_back_one_month():
    assert _available_revenue_month(date(2026, 9, 12)) == (115, 8)


def test_available_revenue_month_before_safety_threshold_goes_back_two_months():
    # 9/11（day=11<12）：8月營收還沒公告完成，只能用7月的
    assert _available_revenue_month(date(2026, 9, 11)) == (115, 7)


def test_available_revenue_month_handles_year_rollover():
    # 1月初（day<12）要回推2個月，跨到前一年的11月
    assert _available_revenue_month(date(2026, 1, 5)) == (114, 11)


def test_available_revenue_month_handles_single_month_rollover_at_year_boundary():
    # 1月中（day>=12）回推1個月，跨到前一年的12月
    assert _available_revenue_month(date(2026, 1, 15)) == (114, 12)


def test_available_revenue_month_not_the_same_calendar_month_as_input():
    """2026-09-29修正的核心bug：不能回傳跟輸入日期同一個月份——T當月自己的
    營收T當下不可能公告完成（要等下個月10號左右），這是最直接驗證bug
    修好的斷言。"""

    result_year_roc, result_month = _available_revenue_month(date(2026, 9, 21))
    assert (result_year_roc, result_month) != (2026 - 1911, 9)
