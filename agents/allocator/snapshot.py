"""
Allocator 各步驟共用的輸入：信號方向常數與 PortfolioSnapshot。

不做什麼：不計算配置，只回答「目前持有多少、信號是什麼」。
上游：AllocatorAgent.run() 從 PipelineState 建立。
不變量：目前權重一律用前一日收盤價計，跟前一日淨值同一個時間點。
"""

from dataclasses import dataclass

from utils.runtime.state_manager import PipelineState


BUY, SELL, HOLD = "BUY", "SELL", "HOLD"


@dataclass(frozen=True)
class PortfolioSnapshot:
    """配置當下已知的事實：Strategist 信號、目前持股、行情、前一日收盤淨值。

    「目前權重」一律用前一日收盤價（order_sizing_close）算，跟 account_value 同一個時間點；
    當日成交均價要收盤後才知道，寫 D-Plan 當下還不存在。
    """

    signal_analysis: dict
    current_holdings: dict
    market_data: dict
    account_value: float

    @classmethod
    def from_state(cls, state: PipelineState) -> "PortfolioSnapshot":
        """沒持有的候補股不放進 signal_analysis：一般配置不給錢，只有補檔數時才由 feedback 另外讀。"""

        holdings = state["current_holdings"]
        unheld_bench = set(state.get("bench_stocks", [])) - set(holdings)
        signals = {code: signal for code, signal in state["signal_analysis"].items() if code not in unheld_bench}
        return cls(signals, holdings, state["market_data"], state["account_value"])

    def action_of(self, code: str) -> str | None:
        return self.signal_analysis.get(code, {}).get("action")

    def codes_with(self, action: str) -> list[str]:
        """信號是 action 的股票，順序同 signal_analysis。"""

        return [code for code, signal in self.signal_analysis.items() if signal.get("action") == action]

    def shares_of(self, code: str) -> int:
        return self.current_holdings.get(code, {}).get("shares", 0)

    def current_weight(self, code: str) -> float:
        """目前實際持股權重 = 持股股數 × 前一日收盤價 ÷ 前一日淨值；沒持股或沒行情為 0。"""

        current_shares = self.shares_of(code)
        indicators = self.market_data.get(code)
        if not current_shares or not indicators or not self.account_value:
            return 0.0
        return current_shares * indicators["order_sizing_close"] / self.account_value
