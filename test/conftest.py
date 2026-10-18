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
