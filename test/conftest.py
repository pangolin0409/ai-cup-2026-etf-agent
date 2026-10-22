"""pytest 設定：把專案根目錄加進 sys.path，讓測試可以直接 `from agents... import ...`。"""

import sys
from pathlib import Path

import pytest

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


@pytest.fixture(autouse=True)
def isolate_run_event_log(tmp_path, monkeypatch):
    """main.py／settle.py 每次執行都會追加 logs/events/{作業日}.jsonl（#21），

    測試一律改寫到 tmp_path，不然跑一次 pytest 就在真實事件檔裡塞假事件。
    """

    from config import settings

    monkeypatch.setattr(settings, "EVENTS_DIR", tmp_path / "events")


@pytest.fixture(autouse=True)
def isolate_memory_store(tmp_path, monkeypatch):
    """settle.py 落定、main.py 讀取的跨天記憶庫（ADR-0012）一律導到 tmp_path，不碰真實的 data/memory_store.json。"""

    from config import settings

    monkeypatch.setattr(settings, "MEMORY_STORE_PATH", tmp_path / "memory" / "memory_store.json")
    monkeypatch.setattr(settings, "MEMORY_HISTORY_DIR", tmp_path / "memory" / "memory_history")


@pytest.fixture(autouse=True)
def isolate_reports_dir(tmp_path, monkeypatch):
    """D-Plan、報告書、資料包存檔都寫 reports/{作業日}/，測試一律導到 tmp_path，不碰真實的 reports/。"""

    from config import settings

    monkeypatch.setattr(settings, "REPORTS_DIR", tmp_path / "reports")
    monkeypatch.setattr(settings, "OFFICIAL_REPORTS_DIR", tmp_path / "official_reports")


class StubGeminiClient:
    """假的 GeminiClient，call_with_guardrail 永遠直接用 fallback_fn，逼系統走規則版路徑。

    測試不該依賴真的呼叫 Gemini（慢、不穩定、非決定性、還要花真的 API 額度），
    Agent 的建構子都支援注入 gemini_client 就是為了這個用途。
    """

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        return fallback_fn(), "fallback_no_llm"


def make_indicators(
    close: float,
    ma20: float,
    ma60: float,
    k: float,
    d: float,
    k_90_percentile: float = 90.0,
    k_10_percentile: float = 10.0,
    bb_pct_b: float = 0.5,
    recent_3day_change_pct: float = 0.0,
    average_price: float | None = None,
    order_sizing_close: float | None = None,
) -> dict:
    """組出一支股票的技術指標 dict，供測試用（欄位對應 market_data.py 的輸出格式）。

    order_sizing_close（前一日收盤價，算下單股數用）預設等於 close，需要測試「下單
    公式用前日收盤價、不是當日均價」這件事時，記得把 order_sizing_close 跟
    average_price 給不同的值，不然測試測不出基準用錯的回歸。

    bb_pct_b（布林通道%B，2026-09-28新增）預設0.5（通道中段，明確不超買）。
    超買賣出的「曾經站上通道」記憶現在存在 holding 的 breakout_seen 欄位
    （見 agents/strategist.py evaluate_overbought_sell()），不是靠比較
    indicators 裡的昨天/今天——測試超買賣出觸發情境時，記得在 holding dict
    傳 breakout_seen=True，並讓這裡的 bb_pct_b<=1.0（今天跌回通道內）。
    """

    return {
        "close": close,
        "order_sizing_close": order_sizing_close if order_sizing_close is not None else close,
        "MA20": ma20,
        "MA60": ma60,
        "K": k,
        "D": d,
        "K_90_percentile": k_90_percentile,
        "K_10_percentile": k_10_percentile,
        "bb_pct_b": bb_pct_b,
        "recent_3day_change_pct": recent_3day_change_pct,
        "average_price": average_price if average_price is not None else close,
    }


import pytest  # noqa: E402

from config import settings  # noqa: E402


@pytest.fixture(autouse=True)
def _disable_llm_inference(monkeypatch):
    """測試一律不打真的 LLM 寫 D-Plan 推論（.env 有金鑰時 build_dplan 預設會用）；
    要測 LLM 路徑就直接傳假的 narrator 進 build_dplan / build_inferences。"""

    monkeypatch.setattr(settings, "ENABLE_LLM_INFERENCE", False)


def _pack_from_simulation(simulated: dict, as_of_date: str, trade_date: str) -> dict:
    """把 settle.simulate_settlement() 的結果照規格書格式包成資料包，當成「主辦方算的跟我們一樣」。"""

    closing_prices = simulated["closing_prices"]
    shares_by_code = {code: h["shares"] for code, h in simulated["holdings"].items() if h.get("shares", 0) > 0}
    nav_tradable = simulated["cash"] + sum(shares * (closing_prices.get(code) or 0.0) for code, shares in shares_by_code.items())
    submitted = simulated["dplan_submitted"]
    return {
        "schema_version": "4.3",
        "doc_type": "DataPack",
        "team_id": settings.TEAM_ID,
        "trade_date": trade_date,
        "as_of_date": as_of_date,
        "generated_at": f"{as_of_date}T16:00:00+08:00",
        "missing": [],
        "prev_day_orders": {
            "outcome": "executed" if submitted else "none",
            "void_reasons": [],
            "excluded_codes": sorted(simulated["unfilled_codes"]) if submitted else [],
        },
        "account": {
            "cash": round(simulated["cash"], 2),
            "cash_ratio_tradable": round(simulated["cash"] / nav_tradable, 6) if nav_tradable else None,
            "nav_tradable": round(nav_tradable, 2),
            "aum": round(nav_tradable, 2),
            "receivable_cash": 0.0,
            "holdings_count": len(shares_by_code),
        },
        "holdings": [
            {
                "code": code,
                "shares": shares,
                "receivable_shares": 0,
                "close_price": closing_prices.get(code),
                "tradable_weight": round(shares * closing_prices[code] / nav_tradable, 6) if closing_prices.get(code) else None,
            }
            for code, shares in sorted(shares_by_code.items())
        ],
        "compliance": {"violations": 0, "notices": 0, "incidents": []},
    }


def settle_with_matching_datapack(date: str, force: bool = False) -> dict:
    """照當天計畫紀錄模擬結算、產生一份內容相符的資料包放進作業日資料夾，再走 settle.py 正式匯入。

    settle.py 只吃主辦方資料包；測試要驗結算、記憶庫落定時，用這個代替主辦方。
    價格要先 stub（settle.fetch_settlement_prices），持倉檔、計畫紀錄要先寫好。
    """

    import json

    import settle as settle_module
    from utils.data.datapack import datapack_search_folders
    from utils.runtime.trading_calendar import next_trading_day
    from utils.settle.settlement import load_plan_record

    trade_date = next_trading_day(date)
    simulated = settle_module.simulate_settlement(load_plan_record(date), date)
    folder = datapack_search_folders(trade_date)[0]
    folder.mkdir(parents=True, exist_ok=True)
    pack_path = folder / f"DataPack_TEST_{trade_date}.json"
    pack_path.write_text(json.dumps(_pack_from_simulation(simulated, date, trade_date), ensure_ascii=False), encoding="utf-8")
    return settle_module.settle_official(settle_module.find_datapack_to_settle(date), force=force)


def with_trade_limits(state: dict) -> dict:
    """手組的 state 補上限制帳（ADR-0013）：開工、Selector 候補、Strategist 信號照正式寫入點寫。

    單元測試直接呼叫 AllocatorAgent.run()，不經過 orchestrator；沒有帳本 Allocator 一檔都不碰。
    """

    from config import settings
    from utils.rules import trade_limit_writers as writers
    from utils.rules.trade_limits import append_limits

    holdings = state.get("current_holdings", {})
    weights = writers.current_weights_of(holdings, state["market_data"], state["account_value"])
    universe = sorted(set(state["signal_analysis"]) | set(holdings))
    risk_off = state.get("semiconductor_risk_off", {}).get("active", False)
    semiconductor_codes = {
        c["code"] for c in state.get("candidate_pool", []) if c.get("sector") == settings.SEMICONDUCTOR_SECTOR_NAME
    } if risk_off else set()
    telecom_codes = [c for c in state["signal_analysis"] if c in settings.TELECOM_DEFENSIVE_WHITELIST] if risk_off else []
    unheld_bench = [c for c in state.get("bench_stocks", []) if c not in holdings]

    limits = writers.opening_limits(universe, weights, set(), semiconductor_codes)
    limits += writers.selector_limits([], unheld_bench, telecom_codes, weights)
    limits += writers.strategist_limits(state["signal_analysis"], weights, set())
    return {**state, "trade_limits": append_limits([], list(state.get("trade_limits", [])) + limits)}
