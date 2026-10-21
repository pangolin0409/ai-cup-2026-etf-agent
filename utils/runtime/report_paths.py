"""
reports/ 底下依作業日分資料夾：一晚的作業（結算 T 的資料包、寫給 T+1 的 D-Plan、報告書）放同一個 reports/{T}/。

作業日＝當晚結算的交易日 T，跟 logs/events/{作業日}.jsonl 同一個慣例（#21）。
D-Plan 檔名照官方規約用交易日 T+1，資料夾用作業日 T，兩者差一個交易日。
不做什麼：不決定 reports/ 根目錄（settings.REPORTS_DIR，TEST_MODE 會導到 reports/test/）。
上游：main.py、utils/dplan/builder.py、utils/rules/submission_tracker.py、dashboard/。
"""

from pathlib import Path

from utils.runtime.trading_calendar import previous_trading_day


def work_date_for_plan(plan_date: str) -> str:
    """寫 T 日 D-Plan 是在 T-1 晚上，跟結算 T-1 同一晚：作業日＝前一個交易日。"""

    try:
        return previous_trading_day(plan_date)
    except ValueError:  # 日期格式錯誤時後面的流程自己會報錯，資料夾先用原字串
        return plan_date


def reports_dir_for_plan(reports_root: Path, plan_date: str) -> Path:
    """這份 D-Plan（交易日 plan_date）與報告書要寫進的資料夾：reports/{作業日}/。"""

    return reports_root / work_date_for_plan(plan_date)


def find_dplan_files(reports_root: Path, plan_date: str, team_id: str = "*") -> list[Path]:
    """找交易日 plan_date 的 D-Plan：先看作業日資料夾，再看 reports/ 根目錄（分資料夾前的舊檔）。"""

    filename = f"D-Plan_{team_id}_{plan_date}.json"
    dated = sorted(reports_dir_for_plan(reports_root, plan_date).glob(filename))
    return dated or sorted(reports_root.glob(filename))
