"""update_active_etf_holdings.py：純離線測試，requests.get一律monkeypatch掉，
不連真的網路（見conftest/CLAUDE.md的offline測試原則）。
"""

import json

from config import settings
import update_active_etf_holdings as update_mod


class _FakeResponse:
    def __init__(self, payload: dict):
        self._payload = payload

    def raise_for_status(self) -> None:
        pass

    def json(self) -> dict:
        return self._payload


def test_fetch_fundmeow_holdings_picks_most_recent_available_date_per_etf(monkeypatch):
    """00982A兩天都有資料要取較新的那天；00409A今天沒資料，要自動退回前一天的。"""

    payload = {
        "etf_holdings": {
            "2026-10-06": {
                "00982A": [{"rank": 1, "code": "2330", "weight_pct": 20.0}],
                "00409A": [{"rank": 1, "code": "LITE", "weight_pct": 8.42}],
            },
            "2026-10-07": {
                "00982A": [
                    {"rank": 2, "code": "2454", "weight_pct": 10.0},
                    {"rank": 1, "code": "2330", "weight_pct": 19.0},
                ],
            },
        }
    }
    monkeypatch.setattr(update_mod.requests, "get", lambda url, timeout: _FakeResponse(payload))

    result = update_mod.fetch_fundmeow_holdings(top_n=15)

    assert result["00982A"]["data_date"] == "2026-10-07"
    assert result["00982A"]["top_holdings"] == {"2330": 0.19, "2454": 0.1}
    assert result["00409A"]["data_date"] == "2026-10-06"  # 今天沒有，退回昨天


def test_fetch_fundmeow_holdings_sorts_by_rank_and_takes_top_n(monkeypatch):
    payload = {
        "etf_holdings": {
            "2026-10-07": {
                "00982A": [
                    {"rank": 2, "code": "2454", "weight_pct": 10.0},
                    {"rank": 1, "code": "2330", "weight_pct": 20.0},
                    {"rank": 3, "code": "2317", "weight_pct": 5.0},
                ]
            }
        }
    }
    monkeypatch.setattr(update_mod.requests, "get", lambda url, timeout: _FakeResponse(payload))

    result = update_mod.fetch_fundmeow_holdings(top_n=2)

    assert result["00982A"]["top_holdings"] == {"2330": 0.2, "2454": 0.1}  # 只取rank 1,2


def test_update_active_etf_holdings_writes_merged_result_with_last_updated(tmp_path, monkeypatch):
    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-01-01",
                "etfs": {"00982A": {"name": "主動測試ETF", "top_holdings": {"OLD": 0.5}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)
    monkeypatch.setattr(
        update_mod,
        "fetch_fundmeow_holdings",
        lambda top_n: {"00982A": {"top_holdings": {"2330": 0.3, "2454": 0.1}, "data_date": "2026-10-07"}},
    )

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"]["name"] == "主動測試ETF"  # 沿用舊資料裡的ETF名稱
    assert result["etfs"]["00982A"]["top_holdings"] == {"2330": 0.3, "2454": 0.1}
    assert result["etfs"]["00982A"]["last_updated"] == "2026-10-07"
    assert json.loads(existing_path.read_text(encoding="utf-8")) == result  # 真的寫回硬碟


def test_update_active_etf_holdings_keeps_old_data_and_old_last_updated_when_etf_missing_from_fundmeow(
    tmp_path, monkeypatch
):
    """fundmeow對這檔完全沒資料時，沿用舊資料，而且last_updated要維持舊的日期，
    不能蓋成今天——否則檔案會看起來好像今天剛更新，掩蓋真正的資料新鮮度。
    """

    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-01-01",
                "etfs": {
                    "00982A": {
                        "name": "主動測試ETF",
                        "top_holdings": {"2330": 0.5},
                        "last_updated": "2026-09-19",
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)
    monkeypatch.setattr(update_mod, "fetch_fundmeow_holdings", lambda top_n: {})

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"] == {
        "name": "主動測試ETF",
        "top_holdings": {"2330": 0.5},
        "last_updated": "2026-09-19",
    }


def test_update_active_etf_holdings_migrates_entries_without_last_updated_field(tmp_path, monkeypatch):
    """舊版檔案的entry沒有last_updated欄位（只有一個全域as_of_date）時，第一次
    migrate要有個合理的退回值，不能直接KeyError或憑空填今天。
    """

    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-09-19",
                "etfs": {"00982A": {"name": "主動測試ETF", "top_holdings": {"2330": 0.5}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)
    monkeypatch.setattr(update_mod, "fetch_fundmeow_holdings", lambda top_n: {})

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"]["last_updated"] == "2026-09-19"  # 退回舊檔案的全域as_of_date


def test_update_active_etf_holdings_keeps_all_old_data_on_total_fundmeow_failure(tmp_path, monkeypatch):
    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-01-01",
                "etfs": {
                    "00982A": {"name": "主動測試ETF", "top_holdings": {"2330": 0.5}, "last_updated": "2026-09-19"}
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)

    def failing_fetch(top_n):
        raise RuntimeError("網路逾時")

    monkeypatch.setattr(update_mod, "fetch_fundmeow_holdings", failing_fetch)

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"] == {
        "name": "主動測試ETF",
        "top_holdings": {"2330": 0.5},
        "last_updated": "2026-09-19",
    }
