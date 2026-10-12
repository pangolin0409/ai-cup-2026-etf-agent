"""dashboard/：唯讀儀表板。資料層用假資料測計算，畫面用 Streamlit AppTest 跑一次
確認不報錯。全部不連網路（收盤價抓取被替換掉）。"""

import json
from datetime import datetime
from pathlib import Path

import pandas as pd
import pytest

from config import settings
from dashboard import data_access as da

UNIVERSE = {
    "2330": {"name": "台積電", "market_type": "上市", "sector": "半導體業"},
    "2412": {"name": "中華電", "market_type": "上市", "sector": "通信網路業"},
}


def _write_snapshot(history_dir, date, account_value, cash, holdings, closing_prices=None):
    history_dir.mkdir(parents=True, exist_ok=True)
    snapshot = {"date": date, "account_value": account_value, "cash": cash, "holdings": holdings}
    if closing_prices is not None:
        snapshot["closing_prices"] = closing_prices
    (history_dir / f"portfolio_{date}.json").write_text(json.dumps(snapshot), encoding="utf-8")


@pytest.fixture
def project_root(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "PROJECT_ROOT", tmp_path)
    monkeypatch.setattr(settings, "COMPETITION_START", "2026-10-27")
    monkeypatch.setattr(settings, "INITIAL_CAPITAL", 1_000_000.0)
    return tmp_path


# DASH-01: 持股明細的市值、權重、漲跌、未實現損益都照收盤價算，依權重排序
def test_dash01_holdings_table_calculations():
    snapshot = {
        "account_value": 1_000_000.0,
        "holdings": {
            "2412": {"shares": 1000, "avg_cost": 120.0, "holding_days": 3},
            "2330": {"shares": 1000, "avg_cost": 500.0, "holding_days": 1},
        },
    }
    closes = {"2330": (550.0, "TWSE"), "2412": (125.0, "TWSE")}
    previous = {"2330": (500.0, "TWSE")}  # 2412 前日查不到

    table = da.build_holdings_table(snapshot, closes, previous, UNIVERSE)

    assert list(table["代號"]) == ["2330", "2412"]  # 權重大的在前
    tsmc = table.iloc[0]
    assert tsmc["市值"] == 550_000.0
    assert tsmc["權重"] == pytest.approx(0.55)
    assert tsmc["漲跌%"] == pytest.approx(0.10)
    assert tsmc["未實現損益"] == pytest.approx(50_000.0)
    assert tsmc["張數"] == 1
    assert pd.isna(table.iloc[1]["漲跌%"])  # 查不到前日價就留空，不亂算


# DASH-02: 收盤價缺值時欄位留空，不用成本價冒充
def test_dash02_missing_close_leaves_blank():
    snapshot = {"account_value": 1_000_000.0, "holdings": {"2330": {"shares": 1000, "avg_cost": 500.0}}}
    table = da.build_holdings_table(snapshot, {}, {}, UNIVERSE)
    assert pd.isna(table.iloc[0]["收盤價"]) and pd.isna(table.iloc[0]["市值"])


# DASH-03: 結算快照存的收盤價優先於即時抓的（跟淨值同一份數字）
def test_dash03_snapshot_closing_prices_take_priority():
    resolved = da.resolve_closing_prices({"closing_prices": {"2330": 551.0}}, {"2330": (550.0, "TWSE")})
    assert resolved["2330"] == (551.0, da.PRICE_SOURCE_SNAPSHOT)


# DASH-04: 產業分布含現金，由大到小
def test_dash04_sector_weights_include_cash():
    table = pd.DataFrame([{"產業": "半導體業", "權重": 0.55}, {"產業": "通信網路業", "權重": 0.125}])
    sectors = da.sector_weights(table, cash=325_000.0, account_value=1_000_000.0)
    assert list(sectors["產業"]) == ["半導體業", "現金", "通信網路業"]


# DASH-05: ★ 正式模式只顯示正賽開始日之後的快照，練習期存檔不能混進淨值走勢
def test_dash05_official_mode_hides_practice_period_snapshots(project_root):
    paths = da.paths_for(da.MODE_OFFICIAL)
    _write_snapshot(paths.history_dir, "2026-10-23", 999_000.0, 100.0, {})
    _write_snapshot(paths.history_dir, "2026-10-27", 1_010_000.0, 100.0, {})
    _write_snapshot(paths.history_dir, "2026-10-28", 1_020_100.0, 100.0, {})

    assert da.list_snapshot_dates(paths, da.MODE_OFFICIAL) == ["2026-10-27", "2026-10-28"]
    nav = da.load_nav_history(paths, da.MODE_OFFICIAL)
    assert nav["daily_return"].iloc[1] == pytest.approx(0.01)
    assert nav["cumulative_return"].iloc[1] == pytest.approx(0.0201)


# DASH-06: 練習模式讀 data/test，不受正賽開始日限制
def test_dash06_practice_mode_reads_test_subdir(project_root):
    paths = da.paths_for(da.MODE_PRACTICE)
    assert paths.data_dir == project_root / "data" / "test"
    _write_snapshot(paths.history_dir, "2026-09-21", 1_000_000.0, 100.0, {})
    assert da.list_snapshot_dates(paths, da.MODE_PRACTICE) == ["2026-09-21"]


def _write_portfolio_and_plans(paths, settled_through, plan_dates):
    paths.data_dir.mkdir(parents=True, exist_ok=True)
    (paths.data_dir / "current_portfolio.json").write_text(json.dumps({"date": settled_through}), encoding="utf-8")
    paths.plan_records_dir.mkdir(parents=True, exist_ok=True)
    for date in plan_dates:
        (paths.plan_records_dir / f"plan_{date}.json").write_text("{}", encoding="utf-8")


# DASH-07: 下一步提示：寫好 D-Plan 還沒結算 → 收盤後才提示結算；已結算 → 提示寫下一天
def test_dash07_next_action(project_root):
    paths = da.paths_for(da.MODE_OFFICIAL)

    _write_portfolio_and_plans(paths, "2026-10-27", ["2026-10-28"])
    assert "等今天 14:30 後結算" in da.next_action(paths, datetime(2026, 10, 28, 10, 0))
    assert "settle.py --date 2026-10-28" in da.next_action(paths, datetime(2026, 10, 28, 15, 0))

    _write_portfolio_and_plans(paths, "2026-10-28", ["2026-10-28"])
    assert "main.py --date 2026-10-29" in da.next_action(paths, datetime(2026, 10, 28, 20, 0))


# DASH-08: 畫面冒煙測試：練習模式整頁跑完不報錯，數字卡有值
def test_dash08_app_renders_without_exception(project_root, monkeypatch):
    from streamlit.testing.v1 import AppTest

    paths = da.paths_for(da.MODE_PRACTICE)
    holdings = {"2330": {"shares": 1000, "avg_cost": 500.0, "holding_days": 1}}
    _write_snapshot(paths.history_dir, "2026-09-18", 1_000_000.0, 450_000.0, holdings, {"2330": 550.0})
    _write_snapshot(paths.history_dir, "2026-09-21", 1_010_000.0, 450_000.0, holdings, {"2330": 560.0})
    monkeypatch.setattr(da, "fetch_closing_prices", lambda date, codes, universe: {})

    app = AppTest.from_file(str(Path(da.__file__).resolve().parent / "app.py"), default_timeout=60)
    app.run()
    app.sidebar.radio[0].set_value(da.MODE_PRACTICE).run()

    assert not app.exception
    metrics = {metric.label: metric.value for metric in app.metric}
    assert metrics["淨值"] == "1,010,000"
    assert metrics["當日漲跌"] == "+1.00%"
