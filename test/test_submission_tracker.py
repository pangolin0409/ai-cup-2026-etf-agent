"""utils/rules/submission_tracker.py：22/24 天繳交門檻的純統計邏輯，不連網路。

用 monkeypatch 把 REAL_REPORTS_DIR 換成 tmp_path，避免測試讀寫到專案真實的
reports/ 目錄；比賽期間/門檻用小範圍的假日期，方便湊出剛好卡在邊界的情境。
"""

from config import settings
from utils.rules import submission_tracker
def _seed_dplan_files(reports_dir, team_id: str, dates: list[str]) -> None:
    reports_dir.mkdir(parents=True, exist_ok=True)
    for date_str in dates:
        (reports_dir / f"D-Plan_{team_id}_{date_str}.json").write_text("{}", encoding="utf-8")


def _patch_competition_window(monkeypatch, start: str, end: str, min_required: int) -> None:
    # 測試用固定的假日清單（空集合），不依賴 settings.TWSE_MARKET_HOLIDAYS 真實內容——
    # 那份清單之後會隨著實際公告日期持續增修，測試不該跟著它變動。
    monkeypatch.setattr(settings, "TWSE_MARKET_HOLIDAYS", set())
    monkeypatch.setattr(settings, "COMPETITION_START", start)
    monkeypatch.setattr(settings, "COMPETITION_END", end)
    monkeypatch.setattr(settings, "MIN_REQUIRED_SUBMISSION_DAYS", min_required)


def test_list_trading_days_skips_weekend(monkeypatch):
    monkeypatch.setattr(settings, "TWSE_MARKET_HOLIDAYS", set())
    # 2026-10-26(一)~2026-10-31(六)：週六(10/31)該被排除
    days = submission_tracker.list_trading_days("2026-10-26", "2026-10-31")
    assert "2026-10-31" not in days
    assert days == ["2026-10-26", "2026-10-27", "2026-10-28", "2026-10-29", "2026-10-30"]


def test_list_trading_days_skips_market_holiday(monkeypatch):
    monkeypatch.setattr(settings, "TWSE_MARKET_HOLIDAYS", {"2026-10-28"})
    days = submission_tracker.list_trading_days("2026-10-26", "2026-10-29")
    assert "2026-10-28" not in days


def test_progress_all_submitted_still_qualifiable(monkeypatch, tmp_path):
    _patch_competition_window(monkeypatch, "2026-10-26", "2026-10-30", min_required=4)
    monkeypatch.setattr(submission_tracker, "REAL_REPORTS_DIR", tmp_path)
    all_days = submission_tracker.list_trading_days("2026-10-26", "2026-10-30")
    _seed_dplan_files(tmp_path, "TEAM_TEST", all_days)

    result = submission_tracker.check_submission_progress("2026-10-30", team_id="TEAM_TEST")

    assert result["submitted_count"] == len(all_days)
    assert result["missed_count"] == 0
    assert result["still_qualifiable"] is True


def test_progress_detects_missed_day(monkeypatch, tmp_path):
    _patch_competition_window(monkeypatch, "2026-10-26", "2026-10-30", min_required=4)
    monkeypatch.setattr(submission_tracker, "REAL_REPORTS_DIR", tmp_path)
    all_days = submission_tracker.list_trading_days("2026-10-26", "2026-10-30")
    # 故意漏交第一天
    _seed_dplan_files(tmp_path, "TEAM_TEST", all_days[1:])

    result = submission_tracker.check_submission_progress("2026-10-30", team_id="TEAM_TEST")

    assert result["missed_count"] == 1
    assert result["missed_dates"] == [all_days[0]]


def test_progress_already_impossible_to_qualify(monkeypatch, tmp_path):
    """5天期間、門檻4天：已經漏交2天、只剩1天可交，最多也只能到3天，達不到門檻。"""

    _patch_competition_window(monkeypatch, "2026-10-26", "2026-10-30", min_required=4)
    monkeypatch.setattr(submission_tracker, "REAL_REPORTS_DIR", tmp_path)
    all_days = submission_tracker.list_trading_days("2026-10-26", "2026-10-30")
    # 前4天只交了1天（漏交3天），檢查基準日訂在第4天
    _seed_dplan_files(tmp_path, "TEAM_TEST", all_days[:1])

    result = submission_tracker.check_submission_progress(all_days[3], team_id="TEAM_TEST")

    assert result["still_qualifiable"] is False
    assert "不可能" in result["summary"]


def test_progress_zero_miss_budget_left(monkeypatch, tmp_path):
    """5天期間、門檻4天：已交滿前3天（沒漏交），剩2天，容錯額度應該是1天（可以再漏1天）。"""

    _patch_competition_window(monkeypatch, "2026-10-26", "2026-10-30", min_required=4)
    monkeypatch.setattr(submission_tracker, "REAL_REPORTS_DIR", tmp_path)
    all_days = submission_tracker.list_trading_days("2026-10-26", "2026-10-30")
    _seed_dplan_files(tmp_path, "TEAM_TEST", all_days[:3])

    result = submission_tracker.check_submission_progress(all_days[2], team_id="TEAM_TEST")

    assert result["still_qualifiable"] is True
    assert result["remaining_miss_budget"] == 1


def test_progress_before_competition_window_is_harmless(monkeypatch, tmp_path):
    """練習期（比賽開始前）跑main.py：還沒進入比賽期間，elapsed=0，不該誤判成違規。"""

    _patch_competition_window(monkeypatch, "2026-10-26", "2026-11-27", min_required=22)
    monkeypatch.setattr(submission_tracker, "REAL_REPORTS_DIR", tmp_path)

    result = submission_tracker.check_submission_progress("2026-09-25", team_id="TEAM_TEST")

    assert result["elapsed_trading_days"] == 0
    assert result["submitted_count"] == 0
    assert result["still_qualifiable"] is True
