"""儀表板「復盤」分頁的資料整理（dashboard/review_data.py）與 HTML 嵌入防護（dashboard/review.py）。"""

import json

import pytest

from dashboard import review_data as rd

ACTION_LABELS = {"BUY": "新買", "ADD": "加碼", "TRIM": "減碼", "SELL_ALL": "出清"}
UNIVERSE = {"2382": {"name": "廣達", "sector": "電腦週邊業"}, "2881": {"name": "富邦金", "sector": "金融保險"}}


def _dplan() -> dict:
    """SOX（總經）與廣達法說會推出買廣達；同一則 SOX 也推出賣富邦金；個股技術面兩則。"""

    return {
        "observations": [
            {"obs_id": "O1", "topic": "us_market", "statement": "費半 5 日累積 -1.96%", "source_ref": ["S1"]},
            {"obs_id": "O2", "topic": "earnings_call", "statement": "廣達 AI 伺服器營收翻倍", "source_ref": ["S2"]},
            {"obs_id": "O3", "topic": "stock", "statement": "2382 均線多頭", "source_ref": ["S3"]},
            {"obs_id": "O4", "topic": "stock", "statement": "2881 KD 死叉", "source_ref": ["S3"]},
        ],
        "inferences": [
            {"inf_id": "I1", "premise_refs": ["O1", "O2", "O3"], "logic": "法說會加持", "conclusion": "加碼 2382", "counter_evidence": "費半走弱"},
            {"inf_id": "I2", "premise_refs": ["O1", "O4"], "logic": "動能轉弱", "conclusion": "出清 2881", "counter_evidence": None},
        ],
        "decisions": [
            {"decision_id": "D1", "ticker": "2382", "action": "ADD", "target_weight": 0.05, "inference_refs": ["I1"]},
            {"decision_id": "D2", "ticker": "2881", "action": "SELL_ALL", "target_weight": 0.0, "inference_refs": ["I2"]},
        ],
    }


# REV-01：總經、法說會各自一個節點，個股技術面合成一格；同一則觀察同時推出買和賣時，線標成 MIXED
def test_transmission_graph_collapses_stock_observations_and_marks_mixed_links():
    graph = rd.build_transmission_graph(_dplan(), UNIVERSE, ACTION_LABELS)

    layer0 = [node["name"] for node in graph["nodes"] if node["layer"] == 0]
    assert rd.STOCK_OBSERVATIONS_NODE in layer0
    assert len(layer0) == 3  # O1、O2、個股技術面
    assert [node["name"] for node in graph["nodes"] if node["layer"] == 2] == ["2382 廣達｜加碼 → 5.0%", "2881 富邦金｜出清 → 0.0%"]

    actions = {(link["source"][:2], link["target"][:2]): link["action"] for link in graph["links"]}
    assert actions[("O1", "I1")] == "ADD" and actions[("O1", "I2")] == "SELL_ALL"
    stock_links = [link for link in graph["links"] if link["source"] == rd.STOCK_OBSERVATIONS_NODE]
    assert {link["action"] for link in stock_links} == {"ADD", "SELL_ALL"}


# REV-02：產業權重加總＋現金＝100%；名單外的代號歸「未分類」
def test_sector_weight_history_adds_cash_and_unknown_sector():
    history = rd.sector_weight_history({"2026-10-22": {"2382": 0.3, "2881": 0.2, "9999": 0.1}}, UNIVERSE)
    weights = dict(zip(history["產業"], history["權重"]))
    assert weights == pytest.approx({"電腦週邊業": 0.3, "金融保險": 0.2, rd.UNKNOWN_SECTOR: 0.1, "現金": 0.4})


# REV-03：目標權重取 Allocator 最後一次（被退件重跑過也一樣），且只算委託後有持股的
def test_planned_weights_use_last_allocator_run_and_skip_zero_shares():
    log = {"events": [
        {"agent": "allocator", "output_summary": {"allocation_plan": {"2382": {"final_allocation": 0.09, "target_shares": 1000}}}},
        {"agent": "allocator", "output_summary": {"allocation_plan": {
            "2382": {"final_allocation": 0.05, "target_shares": 1000},
            "2881": {"final_allocation": 0.0, "target_shares": 0},
        }}},
    ]}
    assert rd.planned_weights(log) == {"2382": 0.05}
    assert rd.planned_weights(None) == {}


# REV-04：個股卡：不動的持股把不動理由放第一條；沒寫反方訊號的推論不列
def test_stock_card_for_no_trade_puts_reason_first():
    chain = {
        "action": "不動", "decision": None, "order": None, "no_trade_reason": "容忍區間內，省手續費",
        "inferences": [{"logic": "技術面中性", "counter_evidence": None}],
    }
    card = rd.build_stock_card(chain, confidence=0.55)
    assert card["supports"] == ["容忍區間內，省手續費", "技術面中性"]
    assert card["risks"] == [] and card["shares"] == 0 and card["confidence"] == 0.55


# REV-05：作業日資料夾與根目錄平放的舊檔都找得到，但不往 test/ 等子模式下鑽
def test_list_dplans_reads_dated_and_flat_but_not_other_modes(tmp_path):
    (tmp_path / "2026-10-21").mkdir()
    (tmp_path / "2026-10-21" / "D-Plan_T_2026-10-22.json").write_text("{}", encoding="utf-8")
    (tmp_path / "D-Plan_T_2026-09-14.json").write_text("{}", encoding="utf-8")
    (tmp_path / "test" / "2026-10-20").mkdir(parents=True)
    (tmp_path / "test" / "2026-10-20" / "D-Plan_T_2026-10-21.json").write_text("{}", encoding="utf-8")

    found = rd.list_dplans(rd.ReviewSource("正式", tmp_path, tmp_path))
    assert list(found) == ["2026-09-14", "2026-10-22"]


# REV-06：LLM 寫的文字裡出現 </script> 也不會提早結束嵌入的 <script>
def test_safe_json_escapes_script_close():
    from dashboard.review import _safe_json

    encoded = _safe_json({"tooltip": "推論</script><b>x</b>"})
    assert "</script>" not in encoded
    assert json.loads(encoded) == {"tooltip": "推論</script><b>x</b>"}
