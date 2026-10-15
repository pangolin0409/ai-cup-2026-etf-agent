"""對應 docs/archive/test_cases/06_meta_agent.txt 的測試案例（META-01 ~ META-09）。"""

from conftest import make_indicators, StubGeminiClient

from agents.meta_agent import (
    decide_final_status,
    build_allocation_table,
    MetaAgent,
    ACCEPT,
    ACCEPT_WITH_RISK_WARNING,
    ACCEPT_WITH_COMPLIANCE_WARNING,
    ACCEPT_WITH_DOUBLE_WARNING,
    FALLBACK_TO_CASH,
)


# META-01: 合規通過、風險可接受 -> 直接接受配置
def test_meta01_pass_low_risk_accepts():
    status, _ = decide_final_status({"overall_risk_level": "LOW"}, {"compliance_status": "PASS"})
    assert status == ACCEPT


# META-02: 合規有問題但風險可以接受 -> 接受但附加合規警告
def test_meta02_fail_but_proceed_low_risk():
    status, _ = decide_final_status({"overall_risk_level": "LOW"}, {"compliance_status": "FAIL_BUT_PROCEED"})
    assert status == ACCEPT_WITH_COMPLIANCE_WARNING


# META-03: 合規通過但風險偏高 -> 接受但附加風險警告
def test_meta03_pass_high_risk():
    status, _ = decide_final_status({"overall_risk_level": "HIGH"}, {"compliance_status": "PASS"})
    assert status == ACCEPT_WITH_RISK_WARNING


# META-04: 合規跟風險都有問題 -> 雙重警告
def test_meta04_fail_but_proceed_high_risk():
    status, _ = decide_final_status({"overall_risk_level": "HIGH"}, {"compliance_status": "FAIL_BUT_PROCEED"})
    assert status == ACCEPT_WITH_DOUBLE_WARNING


# META-05: 現金變負數（關鍵違規）-> 全部改成現金，不受風險等級影響
def test_meta05_critical_failure_always_falls_back_regardless_of_risk():
    status_low, _ = decide_final_status({"overall_risk_level": "LOW"}, {"compliance_status": "CRITICAL_FAILURE"})
    status_high, _ = decide_final_status({"overall_risk_level": "HIGH"}, {"compliance_status": "CRITICAL_FAILURE"})
    assert status_low == FALLBACK_TO_CASH
    assert status_high == FALLBACK_TO_CASH


# META-06: 配置方案表格要列出真實的持股明細，不能只有數字統計
def test_meta06_allocation_table_has_full_detail():
    allocation_plan = {
        "2330": {"final_allocation": 0.10, "target_shares": 40000},
        "2881": {"final_allocation": 0.05, "target_shares": 20000},
    }
    stock_details = {
        "2330": {"reason": "報酬率高"},
        "2881": {"reason": "報酬率高且乾淨"},
    }
    candidate_pool = [{"code": "2330", "sector": "半導體"}, {"code": "2881", "sector": "金融"}]
    table = build_allocation_table(allocation_plan, stock_details, candidate_pool)
    assert len(table) == 2
    assert table[0]["code"] == "2330"  # 配置比例較高排前面
    for row in table:
        assert row["code"] and row["sector"] and row["reason"] and row["lots"] >= 0


# META-07: ★ 股票的產業別要從系統資料查，不能依賴AI自己填
def test_meta07_sector_sourced_from_candidate_pool_not_stock_details():
    allocation_plan = {"2330": {"final_allocation": 0.10, "target_shares": 40000}}
    stock_details_without_sector = {"2330": {"reason": "AI 自己重組的資料，沒有 sector 欄位"}}
    candidate_pool = [{"code": "2330", "sector": "半導體"}]
    table = build_allocation_table(allocation_plan, stock_details_without_sector, candidate_pool)
    assert table[0]["sector"] == "半導體"  # 不是「未分類」


def _minimal_meta_state(compliance_status, risk_level="LOW", current_holdings=None, market_data=None):
    return {
        "risk_assessment": {"overall_risk_level": risk_level, "risk_score": 2.0, "risk_warnings": []},
        "compliance_check": {"compliance_status": compliance_status, "violations": []},
        "allocation_plan": {},
        "allocation_summary": {"total_stocks": 0, "total_final_allocation": 0.0, "cash_ratio": 1.0},
        "current_holdings": current_holdings or {},
        "market_data": market_data or {},
        "stock_details": {},
        "candidate_pool": [],
        "selection_summary": "",
        "feedback_history": [],
        "decision_sources": {},
        "date": "2026-09-18",
    }


# META-08: ★ 全部平倉（降級為現金）時，報告書不能當機
def test_meta08_fallback_to_cash_report_does_not_crash():
    current_holdings = {"2330": {"shares": 5000, "avg_cost": 2000.0, "holding_days": 3}}
    market_data = {"2330": make_indicators(close=2400, ma20=2400, ma60=2400, k=50, d=50)}
    state = _minimal_meta_state("CRITICAL_FAILURE", current_holdings=current_holdings, market_data=market_data)
    agent = MetaAgent(gemini_client=StubGeminiClient())
    result = agent.run(state)  # 不能拋例外
    assert result["final_decision"]["final_decision"]["status"] == FALLBACK_TO_CASH
    assert "2330" in result["final_report"]
    assert "全部平倉" in result["final_report"]


# META-09: 沒有任何警告時，警告區塊要顯示「無」不能是空白
def test_meta09_no_warnings_shows_none_not_blank():
    state = _minimal_meta_state("PASS", risk_level="LOW")
    agent = MetaAgent(gemini_client=StubGeminiClient())
    result = agent.run(state)
    assert "- 無" in result["final_report"]
