"""
累積3次警告退賽追蹤：比賽辦法第六節第(十四)點，6項條件（同一天發生多項僅記一次）：

1. 當日未繳交Agent決策報告書
2. 當日結算現金部位為負值或比例超過25%
3. 當日持有個股檔數非介於20-30檔間
4. 當日單一個股持有比例超過淨值10%（台積電25%）
5. 當日持有非150檔個股
6. 當日Agent交易決策與交易行為間不一致（抽檢）

第6項是主辦方事後抽查，我方沒有對應的自我檢查訊號（D-Plan的orders本來就是從
allocation_plan機械算出來的，結構上不會有「決策講一套、委託做另一套」的落差，
所以這裡不特別檢查）；其餘5項對應 agents/compliance_checker.py 產出的
compliance_check["checks"] 逐項狀態，加上main.py是否真的成功寫出D-Plan檔案。

跟 utils/rules/single_stock_overage.py 的5天寬限期是不同的計數方式：這裡是「累積」
（不用連續），滿3次就退賽，需要一份持久化的警告紀錄（data/warning_log.json）。
"""

import json

from config import settings
from utils.runtime.trading_calendar import is_on_or_after_competition_start


def load_warning_log() -> list[dict]:
    """讀取正賽期間的警告紀錄，檔案不存在就回傳空清單（還沒發生過警告）。

    正賽開始日之前（練習期）的紀錄不計入：檔案裡保留著，但累積3次退賽只算正賽。
    """

    path = settings.WARNING_LOG_PATH
    if not path.exists():
        return []
    with open(path, encoding="utf-8") as f:
        warning_log = json.load(f)
    return [entry for entry in warning_log if is_on_or_after_competition_start(entry["date"])]


def save_warning_log(warning_log: list[dict]) -> None:
    settings.WARNING_LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
    settings.WARNING_LOG_PATH.write_text(
        json.dumps(warning_log, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def evaluate_daily_warning(checks: dict, submitted: bool, date: str) -> dict | None:
    """核對今天是不是該記一次警告，回傳觸發原因；沒有違規就回傳 None。

    Args:
        checks: agents/compliance_checker.py 最終（重試結束後）的
            compliance_check["checks"]，找不到某個check key時視為沒問題
            （不主動猜測違規，只根據真的跑出來的結果判斷）。
        submitted: 今天是不是真的成功寫出D-Plan檔案（main.py的dplan_path是否非空）。
        date: 今天的交易日。
    """

    reasons: list[str] = []
    if not submitted:
        reasons.append("當日未繳交Agent決策報告書")

    cash_status = checks.get("cash_ratio", {}).get("status")
    if cash_status in ("FAIL", "CRITICAL"):
        reasons.append("當日結算現金部位為負值或比例超過25%")

    if checks.get("stock_count", {}).get("status") == "FAIL":
        reasons.append("當日持有個股檔數非介於20-30檔間")

    # 單股上限：single_stock_limit（目標權重）跟single_stock_overage（現有部位市值，
    # 含5天寬限期）任一個真的FAIL，都算違規——寬限期內的價格波動超標不算FAIL，
    # 不會誤觸這裡。
    if checks.get("single_stock_limit", {}).get("status") == "FAIL" or checks.get(
        "single_stock_overage", {}
    ).get("status") == "FAIL":
        reasons.append("當日單一個股持有比例超過淨值10%（台積電25%）")

    if checks.get("stock_range", {}).get("status") == "FAIL":
        reasons.append("當日持有非150檔個股")

    if not reasons:
        return None
    return {"date": date, "reasons": reasons}


def update_warning_log(warning_log: list[dict], evaluation: dict | None) -> list[dict]:
    """把今天的核對結果併入警告紀錄（沒有違規就原封不動回傳，同一天不會重複記錄）。"""

    if evaluation is None:
        return warning_log
    updated = [entry for entry in warning_log if entry["date"] != evaluation["date"]]
    updated.append(evaluation)
    return updated


def check_warning_progress(warning_log: list[dict]) -> dict:
    """算出目前累積警告次數，跟距離退賽（累積3次）還有多遠。"""

    total = len(warning_log)
    remaining = max(settings.MAX_WARNING_STRIKES - total, 0)
    disqualified = total >= settings.MAX_WARNING_STRIKES

    if disqualified:
        summary = f"⚠️⚠️⚠️ 警告已累積達{total}次，達到退賽門檻（{settings.MAX_WARNING_STRIKES}次）！"
    elif remaining == 1:
        summary = f"⚠️ 警告已累積{total}次，再1次就會被取消參賽資格。"
    elif total > 0:
        summary = f"警告累積{total}次（門檻{settings.MAX_WARNING_STRIKES}次），還有{remaining}次容錯空間。"
    else:
        summary = "目前沒有任何警告紀錄。"

    return {
        "total_warnings": total,
        "warning_dates": [entry["date"] for entry in warning_log],
        "remaining_strikes": remaining,
        "disqualified": disqualified,
        "summary": summary,
    }
