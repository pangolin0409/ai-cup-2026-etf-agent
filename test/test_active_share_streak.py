"""utils/rules/active_share_streak.py：Active Share連續2個交易日退賽，純函數，不連網路。"""

from utils.rules import active_share_streak as streak_mod
def test_fail_increments_streak():
    streak = {"consecutive_fail_days": 0, "last_date": None}
    updated = streak_mod.update_active_share_streak(streak, "FAIL", "2026-10-27")
    assert updated["consecutive_fail_days"] == 1
    assert updated["last_date"] == "2026-10-27"


def test_consecutive_fail_days_accumulate():
    streak = {"consecutive_fail_days": 1, "last_date": "2026-10-27"}
    updated = streak_mod.update_active_share_streak(streak, "FAIL", "2026-10-28")
    assert updated["consecutive_fail_days"] == 2


def test_pass_resets_streak_to_zero():
    streak = {"consecutive_fail_days": 1, "last_date": "2026-10-27"}
    updated = streak_mod.update_active_share_streak(streak, "PASS", "2026-10-28")
    assert updated["consecutive_fail_days"] == 0


def test_progress_not_disqualified_below_threshold():
    progress = streak_mod.check_active_share_streak_progress({"consecutive_fail_days": 1})
    assert progress["disqualified"] is False
    assert "沒有累積3次的容錯空間" in progress["summary"]


def test_progress_disqualified_at_two_consecutive_days():
    progress = streak_mod.check_active_share_streak_progress({"consecutive_fail_days": 2})
    assert progress["disqualified"] is True
    assert "退賽門檻" in progress["summary"]


def test_progress_zero_days_is_calm_message():
    progress = streak_mod.check_active_share_streak_progress({"consecutive_fail_days": 0})
    assert progress["disqualified"] is False
    assert "沒有連續超標" in progress["summary"]








def test_streak_summary_uses_configured_threshold_not_hardcoded_20_percent():
    """2026-10-07 官方門檻改成 15%，提示文字要跟著設定值走。"""

    from config import settings
    from utils.rules import active_share_streak as streak_module
    summary = streak_module.check_active_share_streak_progress({"consecutive_fail_days": 1})["summary"]
    assert f"{settings.ACTIVE_SHARE_MINIMUM_RATIO:.0%}" in summary
    assert "20%" not in summary
