"""pytest 設定：把專案根目錄加進 sys.path，讓測試可以直接 `from agents... import ...`。"""

import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))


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
    recent_3day_change_pct: float = 0.0,
    average_price: float | None = None,
    order_sizing_close: float | None = None,
) -> dict:
    """組出一支股票的技術指標 dict，供測試用（欄位對應 market_data.py 的輸出格式）。

    order_sizing_close（前一日收盤價，算下單股數用）預設等於 close，需要測試「下單
    公式用前日收盤價、不是當日均價」這件事時，記得把 order_sizing_close 跟
    average_price 給不同的值，不然測試測不出基準用錯的回歸。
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
        "recent_3day_change_pct": recent_3day_change_pct,
        "average_price": average_price if average_price is not None else close,
    }
