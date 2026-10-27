"""reports/ 依作業日分資料夾（utils/runtime/report_paths.py）。"""

from utils.runtime.report_paths import find_dplan_files, reports_dir_for_plan, work_date_for_plan


# RPT-01：交易日 10/28 的 D-Plan 在 10/27 晚上寫，資料夾是 10/27；跨週末 10/26（一）的作業日是 10/23（五）
def test_work_date_is_previous_trading_day():
    assert work_date_for_plan("2026-10-28") == "2026-10-27"
    assert work_date_for_plan("2026-10-27") == "2026-10-22"  # 10/23 休市、10/26 補假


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


# RPT-03：★ 主辦方原檔（DataPack_16_<交易日>.json）已放在作業日資料夾 → 匯入存檔不再寫第二份
def test_archive_datapack_reuses_organizer_file_in_dated_folder():
    import json

    from config import settings
    from utils.data.datapack import archive_datapack, load_archived_datapack

    pack = {"doc_type": "DataPack", "trade_date": "2026-10-22", "as_of_date": "2026-10-21", "holdings": []}
    folder = settings.REPORTS_DIR / "2026-10-21"
    folder.mkdir(parents=True)
    organizer_file = folder / "DataPack_16_2026-10-22.json"
    organizer_file.write_text(json.dumps(pack), encoding="utf-8")

    assert archive_datapack(pack) == organizer_file
    assert [path.name for path in folder.iterdir()] == ["DataPack_16_2026-10-22.json"]
    assert load_archived_datapack("2026-10-22") == pack


# RPT-04：10/21 前存在 settings.DATAPACKS_DIR 的舊資料包，對帳仍讀得到
def test_load_archived_datapack_falls_back_to_legacy_dir(tmp_path, monkeypatch):
    import json

    from config import settings
    from utils.data.datapack import archive_datapack, load_archived_datapack

    monkeypatch.setattr(settings, "DATAPACKS_DIR", tmp_path / "legacy")
    settings.DATAPACKS_DIR.mkdir()
    old_pack = {"trade_date": "2026-10-14", "as_of_date": "2026-10-13"}
    (settings.DATAPACKS_DIR / "datapack_2026-10-14.json").write_text(json.dumps(old_pack), encoding="utf-8")
    assert load_archived_datapack("2026-10-14") == old_pack

    new_pack = {"trade_date": "2026-10-28", "as_of_date": "2026-10-27"}
    assert archive_datapack(new_pack) == settings.REPORTS_DIR / "2026-10-27" / "datapack_2026-10-28.json"
