"""utils/rules/warning_tracker.py：累積3次警告退賽（6項條件合記一組），純函數，不連網路。"""

from utils.rules import warning_tracker as tracker
def test_no_violations_and_submitted_returns_none():
    checks = {
        "cash_ratio": {"status": "PASS"},
        "stock_count": {"status": "PASS"},
        "single_stock_limit": {"status": "PASS"},
        "single_stock_overage": {"status": "PASS"},
        "stock_range": {"status": "PASS"},
    }
    assert tracker.evaluate_daily_warning(checks, submitted=True, date="2026-10-27") is None


def test_not_submitted_triggers_warning():
    result = tracker.evaluate_daily_warning({}, submitted=False, date="2026-10-27")
    assert result is not None
    assert "當日未繳交Agent決策報告書" in result["reasons"]


def test_cash_critical_status_also_triggers_warning():
    """CRITICAL（現金為負）比FAIL更嚴重，也該算進這項違規。"""

    checks = {"cash_ratio": {"status": "CRITICAL"}}
    result = tracker.evaluate_daily_warning(checks, submitted=True, date="2026-10-27")
    assert "當日結算現金部位為負值或比例超過25%" in result["reasons"]


def test_single_stock_overage_fail_triggers_warning_not_grace_period():
    """寬限期內（PASS）不算違規，只有真的FAIL（加碼造成/寬限期到期）才算。"""

    checks_grace = {"single_stock_overage": {"status": "PASS"}}
    assert tracker.evaluate_daily_warning(checks_grace, submitted=True, date="2026-10-27") is None

    checks_fail = {"single_stock_overage": {"status": "FAIL"}}
    result = tracker.evaluate_daily_warning(checks_fail, submitted=True, date="2026-10-27")
    assert "當日單一個股持有比例超過淨值10%（台積電25%）" in result["reasons"]


def test_multiple_violations_same_day_still_one_entry():
    checks = {
        "cash_ratio": {"status": "FAIL"},
        "stock_count": {"status": "FAIL"},
    }
    result = tracker.evaluate_daily_warning(checks, submitted=True, date="2026-10-27")
    assert len(result["reasons"]) == 2  # 兩個原因都記，但這是同一筆entry（一天只算一次）


def test_update_warning_log_appends_and_dedupes_same_date():
    log = [{"date": "2026-10-27", "reasons": ["舊的"]}]
    new_evaluation = {"date": "2026-10-28", "reasons": ["新的"]}
    updated = tracker.update_warning_log(log, new_evaluation)
    assert len(updated) == 2

    # 同一天重跑一次main.py，不該疊加成兩筆
    updated_again = tracker.update_warning_log(updated, {"date": "2026-10-28", "reasons": ["新的-重跑"]})
    assert len(updated_again) == 2
    assert [e for e in updated_again if e["date"] == "2026-10-28"][0]["reasons"] == ["新的-重跑"]


def test_update_warning_log_none_evaluation_is_noop():
    log = [{"date": "2026-10-27", "reasons": ["x"]}]
    assert tracker.update_warning_log(log, None) == log


def test_check_warning_progress_under_threshold():
    log = [{"date": "2026-10-27", "reasons": ["x"]}]
    progress = tracker.check_warning_progress(log)
    assert progress["total_warnings"] == 1
    assert progress["remaining_strikes"] == 2
    assert progress["disqualified"] is False


def test_check_warning_progress_disqualified_at_three():
    log = [{"date": f"2026-10-2{i}", "reasons": ["x"]} for i in range(7, 10)]
    progress = tracker.check_warning_progress(log)
    assert progress["total_warnings"] == 3
    assert progress["disqualified"] is True
    assert "退賽" in progress["summary"]


def test_load_warning_log_ignores_practice_period_entries(tmp_path, monkeypatch):
    """★ 練習期（正賽開始日之前）的警告不能帶進正賽的累積3次計數。"""

    import json

    from config import settings

    log_path = tmp_path / "warning_log.json"
    log_path.write_text(
        json.dumps(
            [
                {"date": "2026-10-20", "reasons": ["當日未繳交Agent決策報告書"]},
                {"date": "2026-10-23", "reasons": ["當日持有個股檔數非介於20-30檔間"]},
                {"date": "2026-10-27", "reasons": ["當日未繳交Agent決策報告書"]},
            ]
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "WARNING_LOG_PATH", log_path)
    monkeypatch.setattr(settings, "COMPETITION_START", "2026-10-27")

    warning_log = tracker.load_warning_log()
    assert [entry["date"] for entry in warning_log] == ["2026-10-27"]
    assert tracker.check_warning_progress(warning_log)["total_warnings"] == 1
