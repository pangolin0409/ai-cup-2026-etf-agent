"""reports/ 依作業日分資料夾（utils/runtime/report_paths.py）。"""

from utils.runtime.report_paths import find_dplan_files, reports_dir_for_plan, work_date_for_plan


# RPT-01：交易日 10/28 的 D-Plan 在 10/27 晚上寫，資料夾是 10/27；跨週末 10/26（一）的作業日是 10/23（五）
def test_work_date_is_previous_trading_day():
    assert work_date_for_plan("2026-10-28") == "2026-10-27"
    assert work_date_for_plan("2026-10-26") == "2026-10-23"


# RPT-02：先找作業日資料夾，找不到再找 reports/ 根目錄的舊檔（分資料夾之前寫的）
def test_find_dplan_files_prefers_dated_folder_then_legacy(tmp_path):
    legacy = tmp_path / "D-Plan_T1_2026-10-21.json"
    legacy.write_text("{}", encoding="utf-8")
    assert find_dplan_files(tmp_path, "2026-10-21") == [legacy]

    dated_dir = reports_dir_for_plan(tmp_path, "2026-10-28")
    dated_dir.mkdir()
    dated = dated_dir / "D-Plan_T1_2026-10-28.json"
    dated.write_text("{}", encoding="utf-8")
    assert find_dplan_files(tmp_path, "2026-10-28", "T1") == [dated]
    assert find_dplan_files(tmp_path, "2026-10-29") == []
