"""
Active Share「連續2個交易日」退賽追蹤：比賽辦法第六節第(十三)點——投組前N大持股
與任一檔主動型ETF前N大持股的Active Share若連續2個交易日低於門檻，主辦方有權直接
取消參賽與晉級資格（N、門檻見 settings.ACTIVE_ETF_HOLDINGS_TOP_N／
ACTIVE_SHARE_MINIMUM_RATIO，2026-10-07 官方改成前15大、15%）。

這是獨立於 utils/warning_tracker.py（累積3次、不用連續）的另一套機制，門檻更嚴、
沒有容錯空間，所以用「連續天數」而不是「累積次數」追蹤：只要中間有一天回到PASS，
連續計數就重置為0。
"""

import json

from config import settings
from utils.trading_calendar import is_on_or_after_competition_start

INITIAL_STREAK = {"consecutive_fail_days": 0, "last_date": None}


def load_active_share_streak() -> dict:
    """讀取連續超標天數，檔案不存在就回傳初始狀態（0天）。

    最後一筆紀錄在正賽開始日之前（練習期）就從0天重新起算——練習期最後一天
    不及格，不能讓正賽第一天的不及格被誤判成「連續2天」。
    """

    path = settings.ACTIVE_SHARE_STREAK_PATH
    if not path.exists():
        return dict(INITIAL_STREAK)
    with open(path, encoding="utf-8") as f:
        streak = json.load(f)
    last_date = streak.get("last_date")
    if not last_date or not is_on_or_after_competition_start(last_date):
        return dict(INITIAL_STREAK)
    return streak


def save_active_share_streak(streak: dict) -> None:
    settings.ACTIVE_SHARE_STREAK_PATH.parent.mkdir(parents=True, exist_ok=True)
    settings.ACTIVE_SHARE_STREAK_PATH.write_text(
        json.dumps(streak, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def update_active_share_streak(streak: dict, active_share_status: str, date: str) -> dict:
    """依今天的 Active Share 檢查結果更新連續天數：FAIL累加，PASS歸零。

    Args:
        streak: 目前的追蹤狀態（load_active_share_streak() 的回傳格式）。
        active_share_status: agents/compliance_checker.py 的
            checks["active_share"]["status"]（"PASS" 或 "FAIL"）。
        date: 今天的交易日，記錄進 last_date 方便事後查核。
    """

    if active_share_status == "FAIL":
        return {"consecutive_fail_days": streak.get("consecutive_fail_days", 0) + 1, "last_date": date}
    return {"consecutive_fail_days": 0, "last_date": date}


def check_active_share_streak_progress(streak: dict) -> dict:
    """算出目前連續超標天數，跟距離退賽（連續2天）還有多遠。"""

    consecutive_fail_days = streak.get("consecutive_fail_days", 0)
    threshold = f"{settings.ACTIVE_SHARE_MINIMUM_RATIO:.0%}"
    disqualified = consecutive_fail_days >= settings.ACTIVE_SHARE_MAX_CONSECUTIVE_FAIL_DAYS

    if disqualified:
        summary = (
            f"⚠️⚠️⚠️ Active Share已連續{consecutive_fail_days}個交易日低於{threshold}，"
            f"達到退賽門檻（連續{settings.ACTIVE_SHARE_MAX_CONSECUTIVE_FAIL_DAYS}天）！"
        )
    elif consecutive_fail_days == 1:
        summary = (
            f"⚠️ Active Share今天已經低於{threshold}，明天再低於{threshold}就會被取消參賽資格"
            "（這條規則沒有累積3次的容錯空間）。"
        )
    else:
        summary = "Active Share目前沒有連續超標。"

    return {
        "consecutive_fail_days": consecutive_fail_days,
        "disqualified": disqualified,
        "summary": summary,
    }
