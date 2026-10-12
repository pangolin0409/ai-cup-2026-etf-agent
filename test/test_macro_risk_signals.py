"""utils/macro_risk_signals.py：半導體risk-off防禦訊號的狀態機跟持久化，純函數
為主，不連網路（fetch_sox_cumulative_return 需要yfinance，這裡monkeypatch
掉，不實際呼叫）。
"""

import json

from config import settings
from utils import macro_risk_signals as signals_mod


def test_min_hold_transition_enters_immediately_on_single_trigger():
    active, remaining = signals_mod._apply_min_hold_transition(
        raw_triggered=True, active=False, hold_days_remaining=0
    )
    assert active is True
    assert remaining == settings.SOX_RISK_OFF_MIN_HOLD_DAYS


def test_min_hold_transition_stays_active_during_countdown():
    active, remaining = signals_mod._apply_min_hold_transition(
        raw_triggered=False, active=True, hold_days_remaining=2
    )
    assert active is True
    assert remaining == 1


def test_min_hold_transition_exits_when_countdown_reaches_zero():
    active, remaining = signals_mod._apply_min_hold_transition(
        raw_triggered=False, active=True, hold_days_remaining=1
    )
    assert active is False
    assert remaining == 0


def test_min_hold_transition_does_not_reset_countdown_on_repeat_trigger():
    """已經在防禦模式時再次觸發，不該重新計時——見模組說明第4點，高頻訊號上
    重新計時會讓防禦模式卡死（這是對話中實測驗證過、刻意避免的設計）。
    """

    active, remaining = signals_mod._apply_min_hold_transition(
        raw_triggered=True, active=True, hold_days_remaining=1
    )
    assert active is True
    assert remaining == 1  # 維持原本倒數，不是重新變回 SOX_RISK_OFF_MIN_HOLD_DAYS


def test_min_hold_transition_inactive_and_no_trigger_stays_inactive():
    active, remaining = signals_mod._apply_min_hold_transition(
        raw_triggered=False, active=False, hold_days_remaining=0
    )
    assert active is False
    assert remaining == 0


def test_evaluate_triggers_when_cumulative_decline_breaches_threshold(monkeypatch):
    monkeypatch.setattr(
        signals_mod,
        "fetch_sox_cumulative_return",
        lambda as_of_date: (settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT - 1.0, "2026-10-02"),
    )
    result = signals_mod.evaluate_semiconductor_risk_off("2026-10-05", {"active": False, "hold_days_remaining": 0})

    assert result["active"] is True
    assert result["raw_triggered"] is True
    assert result["updated_state"] == {"active": True, "hold_days_remaining": settings.SOX_RISK_OFF_MIN_HOLD_DAYS}
    assert result["sox_as_of_date"] == "2026-10-02"


def test_evaluate_does_not_trigger_when_decline_within_threshold(monkeypatch):
    monkeypatch.setattr(signals_mod, "fetch_sox_cumulative_return", lambda as_of_date: (-0.5, "2026-10-02"))
    result = signals_mod.evaluate_semiconductor_risk_off("2026-10-05", {"active": False, "hold_days_remaining": 0})

    assert result["active"] is False
    assert result["raw_triggered"] is False


def test_evaluate_treats_fetch_failure_as_not_triggered(monkeypatch):
    """抓不到美股資料（網路問題）要安全退回「沒有觸發」，不能讓整條pipeline掛掉。"""

    monkeypatch.setattr(signals_mod, "fetch_sox_cumulative_return", lambda as_of_date: (None, None))
    result = signals_mod.evaluate_semiconductor_risk_off("2026-10-05", {"active": True, "hold_days_remaining": 1})

    assert result["sox_cumulative_return_pct"] is None
    assert result["raw_triggered"] is False
    assert result["active"] is False  # 既有防禦模式倒數原本就剩1天，沒有新觸發，倒數到0解除


def test_load_risk_off_state_missing_file_returns_default(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MACRO_RISK_OFF_STATE_PATH", tmp_path / "does_not_exist.json")
    assert signals_mod.load_risk_off_state() == {"active": False, "hold_days_remaining": 0}


def test_save_and_load_risk_off_state_roundtrip(tmp_path, monkeypatch):
    path = tmp_path / "macro_risk_off_state.json"
    monkeypatch.setattr(settings, "MACRO_RISK_OFF_STATE_PATH", path)

    state = {"active": True, "hold_days_remaining": 2}
    signals_mod.save_risk_off_state(state)

    assert json.loads(path.read_text(encoding="utf-8")) == state
    assert signals_mod.load_risk_off_state() == state
