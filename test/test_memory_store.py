"""跨天記憶庫（ADR-0012，#26）：讀寫往返、開賽隔離、依成交落定，以及 ADR 的不變量 M1–M7。"""

import json

import pytest

import settle as settle_module
from agents.strategist import POSITION_TAG_FULL, POSITION_TAG_HALF_HOLD, StrategistAgent
from config import settings
from conftest import StubGeminiClient, make_indicators, settle_with_matching_datapack
from utils.settle import settlement
from utils.settle.memory_store import (
    attach_position_memory,
    build_memory_proposal,
    commit_memory,
    empty_memory,
    load_memory_store,
    memory_to_pipeline_inputs,
    save_memory_store,
    split_position_memory,
)
from utils.settle.portfolio_writer import settle_positions

PLAN_DATE = "2026-10-28"
PREVIOUS_DATE = "2026-10-27"


def _proposal(**overrides) -> dict:
    proposal = {
        "date": PLAN_DATE,
        "reentry_cooldown_tracker": {},
        "overage_tracker": {},
        "active_share_streak": {"consecutive_fail_days": 0, "last_date": PLAN_DATE},
        "last_target_weights": {},
        "semiconductor_risk_off": {"active": False, "hold_days_remaining": 0},
    }
    return {**proposal, **overrides}


def _held(shares: int = 1000, position_tag: str = POSITION_TAG_FULL, breakout_seen: bool = False) -> dict:
    return {"shares": shares, "avg_cost": 100.0, "holding_days": 10, "position_tag": position_tag, "breakout_seen": breakout_seen}


# MEM-01（M7）：存檔再讀回內容不變，另存一份當天的歷史檔給回放
def test_mem01_save_and_load_roundtrip_with_history():
    memory = commit_memory(empty_memory(), _proposal(), {"2330": _held(position_tag=POSITION_TAG_HALF_HOLD)}, PLAN_DATE)
    save_memory_store(memory)

    assert load_memory_store() == memory
    history = json.loads((settings.MEMORY_HISTORY_DIR / f"memory_{PLAN_DATE}.json").read_text(encoding="utf-8"))
    assert history == memory


# MEM-02：沒有記憶庫（第一次跑）＝空記憶，不當成錯誤
def test_mem02_missing_store_returns_empty_memory():
    assert load_memory_store() == empty_memory()
    inputs = memory_to_pipeline_inputs(empty_memory())
    assert inputs["risk_off_state"] == {"active": False, "hold_days_remaining": 0}
    assert inputs["active_share_streak"] == {"consecutive_fail_days": 0, "last_date": None}


# MEM-03（M6）：★ 開賽前的單股超限與 Active Share 紀錄不帶進正賽
def test_mem03_practice_period_records_dropped_on_read(monkeypatch):
    monkeypatch.setattr(settings, "COMPETITION_START", "2026-10-27")
    memory = empty_memory()
    memory["stocks"] = {"2330": {"over_limit_since": "2026-10-21"}, "2454": {"over_limit_since": "2026-10-28"}}
    memory["portfolio"]["active_share_streak"] = {"consecutive_fail_days": 1, "last_date": "2026-10-23"}

    inputs = memory_to_pipeline_inputs(memory)
    assert inputs["overage_tracker"] == {"2454": {"over_since": "2026-10-28"}}
    assert inputs["active_share_streak"] == {"consecutive_fail_days": 0, "last_date": None}

    memory["portfolio"]["active_share_streak"] = {"consecutive_fail_days": 1, "last_date": "2026-10-27"}
    assert memory_to_pipeline_inputs(memory)["active_share_streak"]["consecutive_fail_days"] == 1


# MEM-04：記憶庫 ↔ 舊追蹤器格式、倉位標籤補回／拆出持股，來回一致
def test_mem04_conversion_roundtrip():
    holdings = {"2330": _held(position_tag=POSITION_TAG_HALF_HOLD, breakout_seen=True), "2317": _held()}
    memory = commit_memory(
        empty_memory(),
        _proposal(reentry_cooldown_tracker={"2303": PLAN_DATE}, overage_tracker={"2330": {"over_since": PLAN_DATE}}),
        holdings,
        PLAN_DATE,
    )
    plain_holdings, _ = split_position_memory(holdings)

    assert "position_tag" not in plain_holdings["2330"]
    assert attach_position_memory(plain_holdings, memory) == holdings
    inputs = memory_to_pipeline_inputs(memory)
    assert inputs["reentry_cooldown_tracker"] == {"2303": PLAN_DATE}
    assert inputs["overage_tracker"] == {"2330": {"over_since": PLAN_DATE}}


# MEM-05（M2）：★ 提案全賣但沒成交（結算後還有持股）→ 冷卻期沿用前一天；有成交才開始冷卻
def test_mem05_unfilled_full_sell_does_not_start_cooldown():
    previous = commit_memory(empty_memory(), _proposal(date=PREVIOUS_DATE), {"2303": _held(), "6239": _held()}, PREVIOUS_DATE)
    proposal = _proposal(reentry_cooldown_tracker={"2303": PLAN_DATE, "6239": PLAN_DATE})
    settled_holdings = {"2303": _held()}  # 2303 沒成交，6239 賣光

    committed = commit_memory(previous, proposal, settled_holdings, PLAN_DATE)
    assert "sold_out_on" not in committed["stocks"]["2303"]
    assert committed["stocks"]["6239"] == {"sold_out_on": PLAN_DATE}


# MEM-06（M5）：★ 全賣後個股記憶只留 sold_out_on；新進場從 Full／false 開始
def test_mem06_sold_out_keeps_only_cooldown_and_new_entry_starts_full():
    previous = commit_memory(
        empty_memory(), _proposal(date=PREVIOUS_DATE), {"2303": _held(position_tag=POSITION_TAG_HALF_HOLD, breakout_seen=True)}, PREVIOUS_DATE
    )
    committed = commit_memory(
        previous,
        _proposal(reentry_cooldown_tracker={"2303": PLAN_DATE}),
        {"2454": _held(position_tag=POSITION_TAG_FULL, breakout_seen=False)},
        PLAN_DATE,
    )
    assert committed["stocks"]["2303"] == {"sold_out_on": PLAN_DATE}
    assert committed["stocks"]["2454"] == {"position_tag": POSITION_TAG_FULL, "breakout_seen": False}


# MEM-07（M3）：每個欄位只有一個來源——倉位標籤只來自結算後持股，投組／市場層只來自提案
def test_mem07_each_field_has_single_source():
    previous = empty_memory()
    previous["portfolio"]["last_target_weights"] = {"2330": 0.2}
    previous["market"]["semiconductor_risk_off"] = {"active": True, "hold_days_remaining": 1}
    proposal = _proposal(last_target_weights={"2317": 0.05})

    committed = commit_memory(previous, proposal, {"2317": _held(position_tag=POSITION_TAG_HALF_HOLD)}, PLAN_DATE)
    assert committed["portfolio"]["last_target_weights"] == {"2317": 0.05}
    assert committed["market"]["semiconductor_risk_off"] == {"active": False, "hold_days_remaining": 0}
    assert committed["stocks"]["2317"]["position_tag"] == POSITION_TAG_HALF_HOLD
    assert committed["as_of"] == PLAN_DATE


# MEM-08：那天沒寫 D-Plan（沒有提案）→ 除倉位標籤外沿用前一天，日期往前推
def test_mem08_no_proposal_carries_previous_memory():
    previous = commit_memory(
        empty_memory(),
        _proposal(date=PREVIOUS_DATE, reentry_cooldown_tracker={"6239": PREVIOUS_DATE}, last_target_weights={"2330": 0.2}),
        {"2330": _held(position_tag=POSITION_TAG_HALF_HOLD)},
        PREVIOUS_DATE,
    )
    committed = commit_memory(previous, None, {"2330": _held(position_tag=POSITION_TAG_HALF_HOLD)}, PLAN_DATE)
    assert committed["stocks"] == previous["stocks"]
    assert committed["portfolio"] == previous["portfolio"]
    assert committed["as_of"] == PLAN_DATE


# MEM-09：提案只收最後的 final_state；last_target_weights 只留還有持股的 final_allocation
def test_mem09_build_proposal_from_final_state():
    final_state = {
        "date": PLAN_DATE,
        "reentry_cooldown_tracker": {"6239": PLAN_DATE},
        "overage_tracker": {"2330": {"over_since": PLAN_DATE}},
        "allocation_plan": {
            "2330": {"final_allocation": 0.24, "target_shares": 1000},
            "6239": {"final_allocation": 0.0, "target_shares": 0},
        },
    }
    streak = {"consecutive_fail_days": 1, "last_date": PLAN_DATE}
    proposal = build_memory_proposal(final_state, {"active": True, "hold_days_remaining": 2}, streak, ["2330", "1216"])

    assert proposal["layer3_codes"] == ["1216", "2330"]
    assert proposal["last_target_weights"] == {"2330": 0.24}
    assert proposal["active_share_streak"] == streak
    assert proposal["semiconductor_risk_off"] == {"active": True, "hold_days_remaining": 2}


# ---------------------------------------------------------------------------
# 跨模組：settle.py 落定記憶庫
# ---------------------------------------------------------------------------


def _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, memory_proposal):
    monkeypatch.setattr(settings, "CURRENT_PORTFOLIO_PATH", tmp_path / "current_portfolio.json")
    monkeypatch.setattr(settings, "PORTFOLIO_HISTORY_DIR", tmp_path / "portfolio_history")
    monkeypatch.setattr(settings, "PLAN_RECORDS_DIR", tmp_path / "plan_records")
    monkeypatch.setattr(settings, "DATAPACKS_DIR", tmp_path / "datapacks")
    monkeypatch.setattr(settings, "WARNING_LOG_PATH", tmp_path / "warning_log.json")
    monkeypatch.setattr(settings, "TEAM_ID", "TEAM_TEST")
    monkeypatch.setattr(
        settle_module, "fetch_settlement_prices",
        lambda date, codes, reference_closes: ({"2890": {"average_price": 44.0, "close": 44.05}}, []),
    )

    holdings = {"2890": {"shares": 5000, "avg_cost": 40.0, "holding_days": 2}}
    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps({"date": "2026-10-07", "cash": 1_000_000.0, "account_value": 1_220_000.0, "holdings": holdings}),
        encoding="utf-8",
    )
    settlement.save_plan_record(
        {
            "date": "2026-10-08",
            "portfolio_date": "2026-10-07",
            "current_cash": 1_000_000.0,
            "current_holdings": {"2890": {**holdings["2890"], "position_tag": POSITION_TAG_FULL, "breakout_seen": True}},
            "orders": orders,
            "dplan_submitted": True,
            "signal_analysis": {"2890": {"position_tag": POSITION_TAG_HALF_HOLD, "breakout_seen": False}},
            "reference_closes": {"2890": 44.65},
            "memory_proposal": memory_proposal,
        }
    )


# MEM-10：★ settle 落定：倉位標籤依成交進記憶庫、持倉檔不再存標籤、提案的冷卻期與權重寫入
def test_mem10_settle_commits_memory_and_strips_tags_from_portfolio(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2500, "decision_ref": "D1"}]
    proposal = _proposal(date="2026-10-08", last_target_weights={"2890": 0.09})
    _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, proposal)

    snapshot = settle_with_matching_datapack("2026-10-08")["snapshot"]
    memory = load_memory_store()

    assert "position_tag" not in snapshot["holdings"]["2890"]
    assert memory["as_of"] == "2026-10-08"
    assert memory["stocks"]["2890"] == {"position_tag": POSITION_TAG_HALF_HOLD, "breakout_seen": False}
    assert memory["portfolio"]["last_target_weights"] == {"2890": 0.09}


# MEM-11（M2）：★ 委託沒成交（T 日查不到均價）→ 倉位標籤沿用盤前，不採用提案的 Half_Hold
def test_mem11_settle_unfilled_keeps_previous_position_memory(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2500, "decision_ref": "D1"}]
    _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, _proposal(date="2026-10-08"))
    monkeypatch.setattr(
        settle_module, "fetch_settlement_prices",
        lambda date, codes, reference_closes: ({"2890": {"average_price": None, "close": 44.05}}, []),
    )

    settle_with_matching_datapack("2026-10-08")
    assert load_memory_store()["stocks"]["2890"] == {"position_tag": POSITION_TAG_FULL, "breakout_seen": True}


# MEM-12（M4）：★ 同一天重跑結算（--force-rollover），記憶庫結果相同
def test_mem12_settle_rerun_is_idempotent(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2500, "decision_ref": "D1"}]
    _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, _proposal(date="2026-10-08"))

    settle_with_matching_datapack("2026-10-08")
    first = load_memory_store()
    settle_with_matching_datapack("2026-10-08", force=True)
    assert load_memory_store() == first


# ---------------------------------------------------------------------------
# 多日：Strategist → 結算 → 記憶庫 → 隔天 Strategist
# ---------------------------------------------------------------------------


def _target_plan_from_signals(holdings: dict, signal_analysis: dict) -> dict:
    """簡化的配置：SELL 照 sell_amount 減碼，其他維持原股數（只為了測記憶，不經 Allocator）。"""

    plan = {}
    for code, holding in holdings.items():
        signal = signal_analysis.get(code, {})
        sell_amount = signal.get("position_action", {}).get("sell_amount", 0.0) if signal.get("action") == "SELL" else 0.0
        plan[code] = {"target_shares": int(holding["shares"] * (1 - sell_amount)), "final_allocation": 0.05}
    return plan


# MEM-13（M1）：★ 停損 -6% 連續 3 天，經記憶庫跨天後只減碼一次（2303 10/07–10/12 連砍三次案例）
def test_mem13_partial_stop_loss_triggers_once_across_days():
    trading_days = ["2026-10-28", "2026-10-29", "2026-10-30"]
    portfolio_holdings = {"2303": {"shares": 1000, "avg_cost": 100.0, "holding_days": 10}}
    save_memory_store(commit_memory(empty_memory(), None, {"2303": _held()}, PREVIOUS_DATE))
    shares_by_day = []

    for day in trading_days:
        memory = load_memory_store()
        holdings = attach_position_memory(portfolio_holdings, memory)
        state = {
            "date": day,
            "market_data": {"2303": make_indicators(close=94, ma20=110, ma60=100, k=40, d=50)},
            "current_holdings": holdings,
            "market_condition": {"is_large_decline": False, "index_change_pct": 0.0},
            "selected_stocks": [],
            "decision_sources": {},
        }
        strategist_output = StrategistAgent(gemini_client=StubGeminiClient()).run(state)
        signal_analysis = strategist_output["signal_analysis"]
        allocation_plan = _target_plan_from_signals(holdings, signal_analysis)
        final_state = {**state, **strategist_output, "allocation_plan": allocation_plan}
        proposal = build_memory_proposal(final_state, {"active": False, "hold_days_remaining": 0}, {"consecutive_fail_days": 0, "last_date": day}, ["2303"])

        settled_holdings, _, _, _ = settle_positions(
            holdings, 0.0, allocation_plan, "ACCEPT", signal_analysis, {"2303": {"average_price": 94.0, "close": 94.0}}
        )
        save_memory_store(commit_memory(memory, proposal, settled_holdings, day))
        portfolio_holdings, _ = split_position_memory(settled_holdings)
        shares_by_day.append(portfolio_holdings["2303"]["shares"])

    assert shares_by_day == [500, 500, 500]
    assert load_memory_store()["stocks"]["2303"]["position_tag"] == POSITION_TAG_HALF_HOLD


@pytest.mark.parametrize("field", ["position_tag", "breakout_seen"])
def test_mem14_position_memory_not_written_to_portfolio_history(tmp_path, monkeypatch, field):
    """MEM-14：持倉歷史快照也不存標籤，避免兩處各存一份又不一致。"""

    orders = [{"ticker": "2890", "side": "SELL", "shares": 2500, "decision_ref": "D1"}]
    _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, _proposal(date="2026-10-08"))
    settle_with_matching_datapack("2026-10-08")

    history = json.loads((settings.PORTFOLIO_HISTORY_DIR / "portfolio_2026-10-08.json").read_text(encoding="utf-8"))
    assert field not in history["holdings"]["2890"]


# MEM-15: ★ Layer3 名單跟著提案落定；那天沒寫 D-Plan（提案 None）就沿用前一天的名單（#33）
def test_mem15_layer3_codes_committed_and_carried_forward():
    committed = commit_memory(empty_memory(), _proposal(layer3_codes=["1216", "2330"]), {}, PLAN_DATE)
    assert committed["portfolio"]["layer3_codes"] == ["1216", "2330"]

    carried = commit_memory(committed, None, {}, "2026-10-09")
    assert carried["portfolio"]["layer3_codes"] == ["1216", "2330"]


# MEM-16：★ 主辦方把委託排除（excluded_codes）＝沒成交，倉位標籤沿用盤前，不採用提案的 Half_Hold
def test_mem16_official_excluded_order_keeps_previous_position_memory(tmp_path, monkeypatch):
    orders = [{"ticker": "2890", "side": "SELL", "shares": 2500, "decision_ref": "D1"}]
    _write_plan_with_memory_proposal(tmp_path, monkeypatch, orders, _proposal(date="2026-10-08"))
    pack = {
        "schema_version": "4.3", "doc_type": "DataPack", "team_id": "TEAM_TEST",
        "trade_date": "2026-10-12", "as_of_date": "2026-10-08", "generated_at": "2026-10-08T18:58:18+08:00",
        "missing": [],
        "prev_day_orders": {"outcome": "executed", "void_reasons": [], "excluded_codes": ["2890"]},
        "account": {"cash": 1_000_000.0, "nav_tradable": 1_220_250.0, "aum": 1_220_250.0, "receivable_cash": 0.0},
        "holdings": [{"code": "2890", "shares": 5000, "receivable_shares": 0, "close_price": 44.05}],
        "compliance": {"violations": 0, "notices": 0, "incidents": []},
    }
    pack_path = tmp_path / "pack.json"
    pack_path.write_text(json.dumps(pack), encoding="utf-8")

    settle_module.settle_official(pack_path)
    assert load_memory_store()["stocks"]["2890"] == {"position_tag": POSITION_TAG_FULL, "breakout_seen": True}
