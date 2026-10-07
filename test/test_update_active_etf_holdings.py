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


def test_fetch_etf_holdings_sorts_by_seq_and_takes_top_n(monkeypatch):
    payload = {
        "stockHoldings": [
            {"seq": 2, "stockCode": "2454", "weight": 10.0},
            {"seq": 1, "stockCode": "2330", "weight": 20.0},
            {"seq": 3, "stockCode": "2317", "weight": 5.0},
        ]
    }
    monkeypatch.setattr(update_mod.requests, "get", lambda url, headers, timeout: _FakeResponse(payload))

    result = update_mod.fetch_etf_holdings("00982A", top_n=2)

    assert result == {"2330": 0.2, "2454": 0.1}  # 只取seq 1,2，且權重轉成小數


def test_fetch_etf_holdings_sends_desktop_user_agent(monkeypatch):
    """wantgoo的API對預設requests的User-Agent會擋，要確認真的帶了桌面瀏覽器標頭。"""

    captured = {}

    def fake_get(url, headers, timeout):
        captured["headers"] = headers
        return _FakeResponse({"stockHoldings": []})

    monkeypatch.setattr(update_mod.requests, "get", fake_get)
    update_mod.fetch_etf_holdings("00982A", top_n=15)

    assert "Chrome" in captured["headers"]["User-Agent"]


def test_update_active_etf_holdings_writes_merged_result(tmp_path, monkeypatch):
    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-01-01",
                "etfs": {
                    "00982A": {"name": "主動測試ETF", "top_holdings": {"OLD": 0.5}},
                },
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)
    monkeypatch.setattr(
        update_mod, "fetch_etf_holdings", lambda code, top_n: {"2330": 0.3, "2454": 0.1}
    )

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"]["name"] == "主動測試ETF"  # 沿用舊資料裡的ETF名稱
    assert result["etfs"]["00982A"]["top_holdings"] == {"2330": 0.3, "2454": 0.1}
    assert json.loads(existing_path.read_text(encoding="utf-8")) == result  # 真的寫回硬碟


def test_update_active_etf_holdings_keeps_old_data_on_fetch_failure(tmp_path, monkeypatch):
    existing_path = tmp_path / "active_etf_holdings.json"
    existing_path.write_text(
        json.dumps(
            {
                "_readme": "舊版",
                "as_of_date": "2026-01-01",
                "etfs": {"00982A": {"name": "主動測試ETF", "top_holdings": {"2330": 0.5}}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(settings, "ACTIVE_ETF_HOLDINGS_PATH", existing_path)

    def failing_fetch(code, top_n):
        raise RuntimeError("網路逾時")

    monkeypatch.setattr(update_mod, "fetch_etf_holdings", failing_fetch)

    result = update_mod.update_active_etf_holdings(top_n=15)

    assert result["etfs"]["00982A"] == {"name": "主動測試ETF", "top_holdings": {"2330": 0.5}}
