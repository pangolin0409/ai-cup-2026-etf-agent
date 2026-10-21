"""
繳交進度追蹤：比賽辦法第四節第(三)點——初賽24個交易日中，至少22日(含)成功繳交
「當日Agent決策報告及交易書」才會被列入排名。少交超過2天，即使還持續交易，也不會被排名。

純唯讀統計，不影響任何交易/配置邏輯：只是掃 reports/{作業日}/ 底下實際寫出來的 D-Plan 檔案，
跟 trading_calendar 算出的官方交易日曆比對，算出「還剩多少容錯額度」。main.py 每次跑完
呼叫一次，印出警示，不會因為這個檢查而中斷 pipeline 本身。

故意不吃 settings.REPORTS_DIR（TEST_MODE 開啟時會被導向 reports/test/）——繳交進度永遠
只看真實繳交紀錄，不能被測試模式的路徑重導向影響判斷。
"""

from config import settings
from utils.runtime.report_paths import find_dplan_files
from utils.runtime.trading_calendar import list_trading_days

REAL_REPORTS_DIR = settings.PROJECT_ROOT / "reports"


def _dplan_submitted(date_str: str, team_id: str) -> bool:
    """那天是否真的有成功寫出D-Plan檔案（= 通過驗證、真的繳交過的證據）。"""

    return bool(find_dplan_files(REAL_REPORTS_DIR, date_str, team_id))


def check_submission_progress(as_of_date: str, team_id: str | None = None) -> dict:
    """算出到 as_of_date 為止的繳交進度，跟22/24天門檻還有多少容錯空間。

    Args:
        as_of_date: 檢查的基準日（通常是main.py這次執行的交易日）。
        team_id: 預設讀 settings.TEAM_ID。

    Returns:
        {
            "trading_days_total": 整個初賽期間的官方交易日總數,
            "elapsed_trading_days": 到as_of_date為止已經過了幾個交易日,
            "submitted_count": 已成功繳交幾天,
            "missed_count": 已經漏交幾天,
            "remaining_trading_days": 剩下還有幾個交易日,
            "max_possible_total": 剩下全部交滿的話，最多能達到幾天,
            "still_qualifiable": 是否還有可能達到22天門檻,
            "remaining_miss_budget": 接下來還能再漏交幾天，門檻依然守得住,
            "summary": 人類可讀的一行摘要,
        }
    """

    if team_id is None:
        team_id = settings.TEAM_ID

    all_trading_days = list_trading_days(settings.COMPETITION_START, settings.COMPETITION_END)
    elapsed_trading_days = [d for d in all_trading_days if d <= as_of_date]
    remaining_trading_days = [d for d in all_trading_days if d > as_of_date]

    submitted_days = [d for d in elapsed_trading_days if _dplan_submitted(d, team_id)]
    missed_days = [d for d in elapsed_trading_days if d not in submitted_days]

    max_possible_total = len(submitted_days) + len(remaining_trading_days)
    still_qualifiable = max_possible_total >= settings.MIN_REQUIRED_SUBMISSION_DAYS
    remaining_miss_budget = max_possible_total - settings.MIN_REQUIRED_SUBMISSION_DAYS

    if not still_qualifiable:
        summary = (
            f"⚠️⚠️ 已經不可能達到{settings.MIN_REQUIRED_SUBMISSION_DAYS}天門檻！"
            f"已交{len(submitted_days)}天、剩{len(remaining_trading_days)}個交易日，"
            f"全部交滿最多也只能到{max_possible_total}天，不會被列入排名。"
        )
    elif remaining_miss_budget <= 0:
        summary = (
            f"⚠️ 容錯額度用完了：已交{len(submitted_days)}/{len(elapsed_trading_days)}天，"
            f"剩下{len(remaining_trading_days)}個交易日一天都不能再漏交，否則跌破"
            f"{settings.MIN_REQUIRED_SUBMISSION_DAYS}天門檻。"
        )
    else:
        summary = (
            f"繳交進度：已交{len(submitted_days)}/{len(elapsed_trading_days)}天"
            f"（漏交{len(missed_days)}天），還可以再漏交{remaining_miss_budget}天。"
        )

    return {
        "trading_days_total": len(all_trading_days),
        "elapsed_trading_days": len(elapsed_trading_days),
        "submitted_count": len(submitted_days),
        "missed_count": len(missed_days),
        "missed_dates": missed_days,
        "remaining_trading_days": len(remaining_trading_days),
        "max_possible_total": max_possible_total,
        "still_qualifiable": still_qualifiable,
        "remaining_miss_budget": remaining_miss_budget,
        "summary": summary,
    }
