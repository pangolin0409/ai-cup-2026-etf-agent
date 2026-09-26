"""layer3_macro_flags.py 的測試：純函數、不連網路。"""

from layer3_macro_flags import match_candidate_flags


def test_shipping_sector_gets_hormuz_risk_flag_only():
    result = match_candidate_flags("航運業")
    risk_ids = [f["flag_id"] for f in result["risk_flag_candidates"]]
    assert risk_ids == ["hormuz_oil_risk"]
    assert result["tailwind_flag_candidates"] == []


def test_ai_supply_chain_sector_gets_rate_and_tailwind_flags():
    result = match_candidate_flags("半導體業")
    risk_ids = {f["flag_id"] for f in result["risk_flag_candidates"]}
    tailwind_ids = {f["flag_id"] for f in result["tailwind_flag_candidates"]}
    assert risk_ids == {"fed_rate_high_debt_risk", "ai_capex_debt_risk"}
    assert tailwind_ids == {
        "ai_server_ramp_tailwind",
        "csp_capacity_shortage_tailwind",
        "tw_kr_chain_upgrade_tailwind",
    }
    # 半導體業不該拿到航運相關的旗標
    assert "hormuz_oil_risk" not in risk_ids


def test_computer_peripheral_sector_same_as_semiconductor():
    """鴻海、和碩、廣達都是電腦週邊業，該拿到跟半導體業一樣的AI供應鏈旗標。"""

    result = match_candidate_flags("電腦週邊業")
    assert len(result["risk_flag_candidates"]) == 2
    assert len(result["tailwind_flag_candidates"]) == 3


def test_sector_without_any_flag_returns_empty_lists():
    """金融保險、電信等目前總經摘要沒討論到的產業，兩個候選陣列都該是空的。"""

    result = match_candidate_flags("金融保險")
    assert result["risk_flag_candidates"] == []
    assert result["tailwind_flag_candidates"] == []

    result = match_candidate_flags("通信網路業")
    assert result["risk_flag_candidates"] == []
    assert result["tailwind_flag_candidates"] == []


def test_unknown_sector_string_returns_empty_lists_not_error():
    result = match_candidate_flags("不存在的產業別")
    assert result["risk_flag_candidates"] == []
    assert result["tailwind_flag_candidates"] == []
