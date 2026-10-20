"""對應 docs/archive/test_cases/05_compliance_checker.txt 的測試案例（COMP-01 ~ COMP-15）。"""

from config import settings
from agents.compliance_checker import (
    check_stock_count,
    check_single_stock_limit,
    check_single_stock_overage,
    check_cash_ratio,
    check_stock_range,
    check_active_share,
    check_trading_restriction,
    _calculate_active_share,
    build_feedback_to_allocator,
    ComplianceCheckerAgent,
    PASS,
    FAIL_WITH_FEEDBACK,
    FAIL_BUT_PROCEED,
    CRITICAL_FAILURE,
)


def _plan(**codes):
    """codes: code -> (final_allocation, target_shares)，target_shares 預設 1000。"""

    return {
        code: {"final_allocation": v[0] if isinstance(v, tuple) else v,
               "target_shares": v[1] if isinstance(v, tuple) else 1000}
        for code, v in codes.items()
    }


# COMP-01: 持股檔數20-30檔內外
def test_comp01_stock_count_range():
    ok = check_stock_count(_plan(**{f"c{i}": 0.03 for i in range(25)}))
    too_few = check_stock_count(_plan(**{f"c{i}": 0.05 for i in range(18)}))
    too_many = check_stock_count(_plan(**{f"c{i}": 0.03 for i in range(32)}))
    assert ok["status"] == "PASS"
    assert too_few["status"] == "FAIL"
    assert too_many["status"] == "FAIL"


# COMP-02: 單股配置上限：台積電25%、其他10%
def test_comp02_single_stock_limit():
    over_tsmc = check_single_stock_limit(_plan(**{settings.TSMC_STOCK_CODE: 0.26, "X": 0.05}))
    over_other = check_single_stock_limit(_plan(**{settings.TSMC_STOCK_CODE: 0.20, "X": 0.11}))
    assert over_tsmc["status"] == "FAIL"
    assert over_other["status"] == "FAIL"


# COMP-03: 現金比例只有「小於25%」這一個規則，沒有下限
def test_comp03_cash_ratio_has_no_lower_bound():
    ok = check_cash_ratio(0.20)
    very_low_but_ok = check_cash_ratio(0.05)  # 官方沒有下限，依然合規
    too_high = check_cash_ratio(0.30)
    assert ok["status"] == "PASS"
    assert very_low_but_ok["status"] == "PASS"
    assert too_high["status"] == "FAIL"


# COMP-04: 現金變成負數是最嚴重的違規
def test_comp04_negative_cash_is_critical():
    result = check_cash_ratio(-0.05)
    assert result["status"] == "CRITICAL"


# COMP-05: 交易後仍持有的股票都必須在官方 150 檔名單內
def test_comp05_stock_range_check():
    official_universe = {"2330": {"name": "台積電"}, "2412": {"name": "中華電"}}
    ok = check_stock_range(_plan(**{"2330": 0.10}), official_universe)
    bad = check_stock_range(_plan(**{"2330": 0.10, "9999": 0.05}), official_universe)
    assert ok["status"] == "PASS"
    assert bad["status"] == "FAIL"
    assert bad["out_of_range_codes"] == ["9999"]


# COMP-05b: ★ 2026-10-12 練習帳本實例：比對的是官方 150 檔（不是 40 檔候選池），
# 而且今天要賣光（target_shares=0）的股票不算持有——原本兩點都錯，13 檔合法持股被誤判
def test_comp05b_stock_range_ignores_stocks_being_sold_out():
    official_universe = {"2330": {"name": "台積電"}, "1605": {"name": "華新"}}
    plan = _plan(**{"2330": 0.10, "1605": (0.0, 0), "9999": (0.0, 0)})  # 1605、9999 今天出清
    assert check_stock_range(plan, official_universe)["status"] == "PASS"


# COMP-06: ★ 整股交易：股數必須是1000的倍數
def test_comp06_whole_lot_check():
    ok = check_trading_restriction({"A": {"target_shares": 3000}})
    bad = check_trading_restriction({"A": {"target_shares": 2437}})
    assert ok["status"] == "PASS"
    assert bad["status"] == "FAIL"


# COMP-07: Active Share完全複製ETF持股
def test_comp07_active_share_identical_to_etf_fails():
    portfolio_top10 = {"A": 0.10, "B": 0.08}
    etf_top10 = {"A": 0.10, "B": 0.08}
    share = _calculate_active_share(portfolio_top10, etf_top10)
    assert share < settings.ACTIVE_SHARE_MINIMUM_RATIO


# COMP-08: Active Share完全不重疊的投組
def test_comp08_active_share_disjoint_passes():
    portfolio_top10 = {"A": 0.10, "B": 0.10, "C": 0.10}
    etf_top10 = {"X": 0.10, "Y": 0.10}
    share = _calculate_active_share(portfolio_top10, etf_top10)
    assert share >= settings.ACTIVE_SHARE_MINIMUM_RATIO


# COMP-09: Active Share要對照「每一檔」ETF，取最差的結果
def test_comp09_active_share_uses_worst_etf():
    allocation_plan = _plan(**{"A": 0.10, "B": 0.08})
    active_etf_holdings = {
        "ETF_SAFE": {"X": 0.10, "Y": 0.08},  # 完全不重疊，安全
        "ETF_RISKY": {"A": 0.10, "B": 0.08},  # 完全重疊，違規
    }
    result = check_active_share(allocation_plan, active_etf_holdings)
    assert result["worst_etf_code"] == "ETF_RISKY"
    assert result["status"] == "FAIL"


# COMP-10: ★ Active Share公式要照官方公式，不能用簡化捷徑
def test_comp10_active_share_uses_official_formula_not_shortcut():
    # 官方公式：0.5 * Σ|Wp - Wb|；不是 1 - Σmin(Wp, Wb) 這個捷徑
    portfolio_top10 = {"A": 0.05, "B": 0.03}
    etf_top10 = {"A": 0.05, "B": 0.03}
    official = _calculate_active_share(portfolio_top10, etf_top10)
    shortcut = 1 - (min(0.05, 0.05) + min(0.03, 0.03))
    assert official == 0.0  # 完全重疊，官方公式應該算出接近0
    assert official != shortcut  # 跟捷徑公式的結果不一樣，證明沒有抄捷徑


# COMP-11: 6項檢查全部通過才算完全合規
def test_comp11_all_checks_pass_gives_pass_status():
    from utils.data.official_universe import load_official_stock_universe

    # 持股名單檢查對照官方 150 檔，這裡要用真的代號（假代號 c0~c24 會被判定名單外）
    official_codes = sorted(code for code in load_official_stock_universe() if code != "2330")[:25]
    allocation_plan = _plan(**{code: (0.87 / 25, 1000) for code in official_codes})
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": [{"code": code} for code in official_codes],
        "active_etf_holdings": {"ETF": {"UNRELATED": 0.5}},
        "allocation_summary": {"cash_ratio": 0.13},
    }
    result = ComplianceCheckerAgent().run(state)
    assert result["compliance_check"]["compliance_status"] == PASS


# COMP-12: 違規但還有重試次數時，退回並附上具體建議
def test_comp12_fail_with_feedback_when_retries_remain():
    allocation_plan = _plan(**{f"c{i}": (0.033, 1000) for i in range(25)})
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": [{"code": f"c{i}"} for i in range(25)],
        "active_etf_holdings": {},
        "allocation_summary": {"cash_ratio": 0.33},  # 超過25%上限
        "compliance_attempt": 0,
    }
    result = ComplianceCheckerAgent().run(state)
    assert result["compliance_check"]["compliance_status"] == FAIL_WITH_FEEDBACK
    assert "cash_adjustment" in result["compliance_check"]["feedback_to_allocator"]


# COMP-13: 現金調整目標要抓在安全水位中點，不是卡在25%邊界
def test_comp13_cash_target_is_safety_mid_not_boundary():
    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "FAIL", "actual": 0.33},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
        "active_share": {"status": "PASS"},
    }
    feedback = build_feedback_to_allocator(checks)
    assert feedback["cash_adjustment"]["target"] == settings.CASH_SAFETY_TARGET_MID


# COMP-14: 重試次數用完後，違規還是存在就降級放行
def test_comp14_retries_exhausted_degrades_to_fail_but_proceed():
    allocation_plan = _plan(**{f"c{i}": (0.033, 1000) for i in range(25)})
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": [{"code": f"c{i}"} for i in range(25)],
        "active_etf_holdings": {},
        "allocation_summary": {"cash_ratio": 0.33},
        "compliance_attempt": settings.MAX_COMPLIANCE_CHECK_RETRIES,
    }
    result = ComplianceCheckerAgent().run(state)
    assert result["compliance_check"]["compliance_status"] == FAIL_BUT_PROCEED


# COMP-15: ★ 持股不在候選池內時，要真的產生移除該股票的修正指令
def test_comp15_stock_range_generates_removal_adjustment():
    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "FAIL", "out_of_range_codes": ["9999"]},
        "active_share": {"status": "PASS"},
    }
    feedback = build_feedback_to_allocator(checks)
    assert feedback["stock_range_adjustment"]["out_of_range_codes"] == ["9999"]


# 額外驗證：現金為負時要觸發 CRITICAL_FAILURE
def test_comp_negative_cash_triggers_critical_failure():
    allocation_plan = _plan(**{f"c{i}": (0.033, 1000) for i in range(25)})
    state = {
        "allocation_plan": allocation_plan,
        "candidate_pool": [{"code": f"c{i}"} for i in range(25)],
        "active_etf_holdings": {},
        "allocation_summary": {"cash_ratio": -0.05},
    }
    result = ComplianceCheckerAgent().run(state)
    assert result["compliance_check"]["compliance_status"] == CRITICAL_FAILURE


# --- 2026-09-25 之後：Active Share 精確反饋（overlap_codes / active_share_adjustment） ---


def test_check_active_share_overlap_codes_sorted_by_etf_weight_desc():
    """FAIL 時要算出「投組前10大」裡跟最差ETF重疊的股票，依ETF權重高到低排。"""

    allocation_plan = _plan(**{"A": 0.10, "B": 0.08, "C": 0.05})
    active_etf_holdings = {
        "ETF_RISKY": {"A": 0.10, "B": 0.08, "C": 0.05, "D": 0.20},  # D不在我們投組裡，不該出現
    }
    result = check_active_share(allocation_plan, active_etf_holdings)
    assert result["status"] == "FAIL"
    assert result["overlap_codes"] == ["A", "B", "C"]  # ETF權重 0.10 > 0.08 > 0.05
    assert "D" not in result["overlap_codes"]


def test_check_active_share_overlap_codes_capped_at_max_stocks(monkeypatch):
    allocation_plan = _plan(**{f"c{i}": 0.01 * (10 - i) for i in range(8)})
    etf_top10 = {f"c{i}": 0.01 * (10 - i) for i in range(8)}
    monkeypatch.setattr(settings, "ACTIVE_SHARE_ADJUSTMENT_MAX_STOCKS", 3)

    result = check_active_share(allocation_plan, {"ETF_RISKY": etf_top10})
    assert len(result["overlap_codes"]) == 3


def test_check_active_share_pass_has_no_overlap_codes_key():
    allocation_plan = _plan(**{"A": 0.10, "B": 0.10, "C": 0.10})
    active_etf_holdings = {"ETF_SAFE": {"X": 0.10, "Y": 0.08}}
    result = check_active_share(allocation_plan, active_etf_holdings)
    assert result["status"] == "PASS"
    assert "overlap_codes" not in result


def test_build_feedback_to_allocator_generates_active_share_adjustment():
    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
        "active_share": {
            "status": "FAIL",
            "worst_etf_code": "ETF_RISKY",
            "worst_active_share": 0.15,
            "overlap_codes": ["A", "B"],
        },
    }
    feedback = build_feedback_to_allocator(checks)
    adjustment = feedback["active_share_adjustment"]
    assert adjustment["overlap_codes"] == ["A", "B"]
    assert adjustment["worst_etf_code"] == "ETF_RISKY"


def test_build_feedback_to_allocator_no_active_share_key_when_pass():
    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
        "active_share": {"status": "PASS"},
    }
    feedback = build_feedback_to_allocator(checks)
    assert "active_share_adjustment" not in feedback


# --- 2026-09-25 之後：single_stock_overage（單股超限5天寬限期） ---


def test_check_single_stock_overage_active_add_is_immediate_fail():
    current_holdings = {"2317": {"shares": 120000, "avg_cost": 100.0, "holding_days": 5}}
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 5000}}  # 今天還在加碼
    result = check_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, overage_tracker={}, date="2026-10-27"
    )
    assert result["status"] == "FAIL"
    assert result["immediate_violations"] == ["2317"]


def test_check_single_stock_overage_price_drift_within_grace_is_pass():
    current_holdings = {"2317": {"shares": 120000, "avg_cost": 100.0, "holding_days": 5}}
    market_data = {"2317": {"order_sizing_close": 100.0}}
    allocation_plan = {"2317": {"shares_to_trade": 0}}  # 沒加碼，純粹股價漲上去
    result = check_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan, overage_tracker={}, date="2026-10-27"
    )
    assert result["status"] == "PASS"  # 寬限期內不算違規
    assert result["grace_period_codes"] == ["2317"]
    assert result["updated_tracker"]["2317"]["over_since"] == "2026-10-27"


def test_check_single_stock_overage_not_over_limit_is_pass_no_message():
    current_holdings = {"2317": {"shares": 50000, "avg_cost": 100.0, "holding_days": 5}}
    market_data = {"2317": {"order_sizing_close": 100.0}}
    result = check_single_stock_overage(
        current_holdings, market_data, 100_000_000, allocation_plan={}, overage_tracker={}, date="2026-10-27"
    )
    assert result["status"] == "PASS"
    assert "message" not in result


def test_build_feedback_to_allocator_generates_single_stock_overage_adjustment():
    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
        "active_share": {"status": "PASS"},
        "single_stock_overage": {
            "status": "FAIL",
            "immediate_violations": ["2317"],
            "expired_violations": ["2330"],
        },
    }
    feedback = build_feedback_to_allocator(checks)
    assert set(feedback["single_stock_overage_adjustment"]["violating_codes"]) == {"2317", "2330"}


def test_build_feedback_to_allocator_no_overage_key_when_check_missing():
    """既有測試手動組的checks字典沒有single_stock_overage這個key時，不該噴KeyError。"""

    checks = {
        "stock_count": {"status": "PASS"},
        "cash_ratio": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
        "active_share": {"status": "PASS"},
    }
    feedback = build_feedback_to_allocator(checks)
    assert "single_stock_overage_adjustment" not in feedback
