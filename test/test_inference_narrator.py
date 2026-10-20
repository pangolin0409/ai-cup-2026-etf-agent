"""utils/dplan/inference_narrator.py 的測試：事實黑板、規則檢查、LLM 審查員、重試迴圈，
以及接進 build_dplan / validate_dplan 之後的行為。全部用假的 LLM client，不連網路。"""

import threading

import pytest

from conftest import make_indicators
from test_dplan_writer import _final_state, _inference_for

from config import settings
from utils.dplan.builder import build_dplan
from utils.dplan.common import DPlanValidationError
from utils.dplan.validation import validate_dplan
from utils.dplan.inference_narrator import (
    KEEP,
    BUY,
    blackboard_for_prompt,
    build_blackboard,
    check_narrative_rules,
    narrate_inference,
    narrate_inferences,
    parse_judge_verdict,
)

GOOD_NARRATIVE = {
    "stock_background": None,
    "technical_view": "均線維持多頭排列，K 值高於 D 值，短線動能延續，技術面支持這次的配置。",
    "risk_counter": None,
}


class FakeWriter:
    """依序回傳預先準備的 JSON；記下每次收到的 prompt，檢查回饋有沒有帶進去。"""

    def __init__(self, replies):
        self.replies = list(replies)
        self.prompts = []
        self._lock = threading.Lock()

    def call_agent(self, prompt, json_mode=True):
        with self._lock:
            self.prompts.append(prompt)
            return dict(self.replies.pop(0)) if len(self.replies) > 1 else dict(self.replies[0])


class FakeJudge:
    def __init__(self, replies):
        self.replies = list(replies)
        self.calls = 0

    def call_agent(self, prompt, json_mode=False):
        self.calls += 1
        return {"text": self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]}


def _blackboard(action=BUY, signal_action="BUY", selection_background=None):
    return build_blackboard(
        code="1101",
        name="台泥",
        action=action,
        action_trigger="今日新買進 1101 台泥 10 張，權重 0.0% → 5.2%。主要原因：列入本週選股名單。",
        drivers=["列入本週選股名單"],
        current_weight=0.0,
        target_weight=0.052,
        selection_background=selection_background,
        signal={"action": signal_action, "confidence": 0.8, "reasoning": "golden_cross_strong=true 原文不該進黑板"},
        indicators=make_indicators(close=100, ma20=105, ma60=100, k=81.3, d=70.2, bb_pct_b=0.8),
        facts={"layer2_score_pct": 78.0, "crowdedness": {"is_crowded": False}},
        weight_limit=0.10,
        in_weekly_selection=True,
    )


def test_narr01_blackboard_has_structured_facts_not_upstream_prose():
    text = blackboard_for_prompt(_blackboard())
    assert "原文不該進黑板" not in text and "golden_cross_strong" not in text
    assert "\"_action\"" not in text  # 規則檢查用的代號不給 LLM 看
    for expected in ("新買進", "0.0% → 5.2%", "81.3", "78%", "均線多頭排列", "單股權重上限", "是否在本週選股名單"):
        assert expected in text


def test_narr01b_blackboard_flags_weight_cap_and_selection_membership():
    at_cap = build_blackboard(**{**_blackboard_kwargs(), "target_weight": 0.0999})
    assert at_cap["actual_action"]["目標權重已達單股上限"] == "是"
    assert at_cap["layer3_summary"]["是否在本週選股名單"].startswith("否")
    assert at_cap["layer3_summary"]["選股評分（動能、法人籌碼、營收成長動能）"] is None  # 名單外不顯示 0%


def test_narr02_passes_on_first_try():
    judge = FakeJudge(["YES"])
    result = narrate_inference(_blackboard(), FakeWriter([GOOD_NARRATIVE]), judge, max_rewrites=2)
    assert result["source"] == "llm" and result["attempts"] == 1 and judge.calls == 1


def test_narr03_rule_failure_feeds_reason_back_and_skips_judge():
    contradicting = {**GOOD_NARRATIVE, "technical_view": "K 值偏高、短線過熱，因此今日減碼觀察後續走勢。"}
    writer, judge = FakeWriter([contradicting, GOOD_NARRATIVE]), FakeJudge(["YES"])
    result = narrate_inference(_blackboard(), writer, judge, max_rewrites=2)

    assert result["source"] == "llm" and result["attempts"] == 2
    assert judge.calls == 1  # 第一版被規則擋下，不浪費審查員呼叫
    assert "今日減碼" in writer.prompts[1] and "上一版沒有通過審查" in writer.prompts[1]


def test_narr04_judge_rejection_feeds_reason_back():
    writer, judge = FakeWriter([GOOD_NARRATIVE]), FakeJudge(["NO: K 值寫成低於 D 值，與黑板相反", "YES"])
    result = narrate_inference(_blackboard(), writer, judge, max_rewrites=2)
    assert result["source"] == "llm" and result["attempts"] == 2
    assert "K 值寫成低於 D 值" in writer.prompts[1]


def test_narr05_falls_back_after_max_rewrites():
    writer, judge = FakeWriter([GOOD_NARRATIVE]), FakeJudge(["NO: 數字不符"])
    result = narrate_inference(_blackboard(), writer, judge, max_rewrites=2)
    assert result["narrative"] is None and result["source"] == "fallback"
    assert result["attempts"] == 3 and len(result["failures"]) == 3


def test_narr06_rules_catch_invented_numbers_and_internal_terms():
    narrative = {**GOOD_NARRATIVE, "technical_view": "bullish_momentum 為 true，K 值 99.9 高於 D 值，動能強勁延續。"}
    problems = "；".join(check_narrative_rules(narrative, _blackboard()))
    assert "99.9" in problems and "bullish_momentum" in problems and "true" in problems


def test_narr07_conflict_must_be_mediated_in_risk_counter():
    blackboard = _blackboard(action=KEEP, signal_action="BUY")  # 技術面喊買，但今日不動
    assert "技術訊號建議買進" in blackboard_for_prompt(blackboard)
    assert any("risk_counter" in p for p in check_narrative_rules(GOOD_NARRATIVE, blackboard))

    mediated = {**GOOD_NARRATIVE, "risk_counter": "雖然技術面看多，但目前權重已接近目標，今日採取觀望、維持原持股。"}
    assert check_narrative_rules(mediated, blackboard) == []


def test_narr08_background_cannot_be_invented():
    narrative = {**GOOD_NARRATIVE, "stock_background": "公司營運穩健，市占持續提升。"}
    assert any("選股背景" in p for p in check_narrative_rules(narrative, _blackboard(selection_background=None)))


@pytest.mark.parametrize(
    "reply, passed",
    [("YES", True), ("yes。", True), ("NO: 方向矛盾", False), ("NO：數字不符", False), ("大致吻合", False)],
)
def test_narr09_judge_reply_parsing(reply, passed):
    assert parse_judge_verdict(reply)[0] is passed


def test_narr10_parallel_narration_isolates_failures():
    class ExplodingWriter(FakeWriter):
        def call_agent(self, prompt, json_mode=True):
            if "1102" in prompt:
                raise RuntimeError("boom")
            return super().call_agent(prompt, json_mode)

    second = build_blackboard(**{**_blackboard_kwargs(), "code": "1102", "name": "亞泥"})
    results = narrate_inferences(
        {"1101": _blackboard(), "1102": second}, ExplodingWriter([GOOD_NARRATIVE]), FakeJudge(["YES"]), max_workers=2
    )
    assert results["1101"]["source"] == "llm"
    assert results["1102"]["source"] == "fallback" and "boom" in results["1102"]["failures"][0]


def _blackboard_kwargs():
    return dict(
        code="1101", name="台泥", action=BUY, action_trigger="今日新買進 1101 台泥 10 張。", drivers=[],
        current_weight=0.0, target_weight=0.052, selection_background=None, signal=None,
        indicators=make_indicators(close=100, ma20=105, ma60=100, k=81.3, d=70.2), facts={},
        weight_limit=0.10, in_weekly_selection=False,
    )


def test_narr11_build_dplan_uses_llm_text_but_keeps_code_headline():
    state = _final_state()
    narrations = {}

    def fake_narrator(blackboards):
        narrations.update(blackboards)
        llm = {"narrative": {**GOOD_NARRATIVE, "risk_counter": "短線漲多，留意回檔。"}, "source": "llm", "attempts": 1, "failures": []}
        failed = {"narrative": None, "source": "fallback", "attempts": 3, "failures": ["x"]}
        return {code: (llm if code == "1101" else failed) for code in blackboards}

    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00", narrator=fake_narrator)
    validate_dplan(
        dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"],
        market_data=state["market_data"], account_value=state["account_value"],
    )

    llm_inference = _inference_for(dplan, "1101")
    assert llm_inference["conclusion"].startswith("今日新買進 1101")  # 標題句由程式組
    assert llm_inference["logic"].startswith("技術面：均線維持多頭排列")
    assert llm_inference["counter_evidence"] == "短線漲多，留意回檔。"

    fallback_inference = _inference_for(dplan, "1102")
    assert fallback_inference["logic"].startswith("今日維持 1102")  # 沒通過驗證 → 原本的模板
    assert narrations["1102"]["_action"] == KEEP


def test_narr12_validate_dplan_rejects_conclusion_contradicting_action():
    state = _final_state()
    dplan = build_dplan(state, "TEAM_TEST", "2026-09-18T08:00:00+08:00")
    _inference_for(dplan, "1102")["conclusion"] = "今日加碼 1102 亞泥 1 張。"  # 實際是不動

    with pytest.raises(DPlanValidationError, match="今日加碼"):
        validate_dplan(
            dplan, state["current_holdings"], state["allocation_plan"], state["allocation_summary"],
            market_data=state["market_data"], account_value=state["account_value"],
        )
