"""
逐步記錄配置調整讓哪幾檔權重變了多少，D-Plan 推論據此說明交易原因。

不做什麼：只記錄，不改變任何計算結果。
下游：build_allocation_plan() 把紀錄放進每檔的 adjustments。
"""


MIN_TRACED_ALLOCATION_CHANGE = 0.0005  # 權重變動小於 0.05% 不記，避免浮點雜訊


class AllocationTrace:
    """記錄每一步配置調整讓哪幾檔權重變了多少。

    Allocator 不產生文字；沒有逐步紀錄，D-Plan 推論只能搬 Selector／Strategist 的說法，
    會跟實際委託矛盾（比賽辦法：決策與交易行為不一致，抽檢記警告）。
    """

    def __init__(self) -> None:
        self.adjustments: dict[str, list[dict]] = {}
        self._previous: dict[str, float] = {}

    def record(self, reason: str, allocation: dict[str, float]) -> None:
        for code in set(self._previous) | set(allocation):
            delta = allocation.get(code, 0.0) - self._previous.get(code, 0.0)
            if abs(delta) >= MIN_TRACED_ALLOCATION_CHANGE:
                self.adjustments.setdefault(code, []).append({"reason": reason, "delta": round(delta, 6)})
        self._previous = dict(allocation)
