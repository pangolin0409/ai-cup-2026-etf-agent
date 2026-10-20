"""
逐步記錄配置調整讓哪幾檔權重變了多少，D-Plan 推論據此說明交易原因。

不做什麼：只記錄，不改變任何計算結果。
下游：build_allocation_plan() 把紀錄放進每檔的 adjustments。
"""


MIN_TRACED_ALLOCATION_CHANGE = 0.0005  # 權重變動小於 0.05% 不記，避免浮點雜訊


class AllocationTrace:
    """記錄每一步配置調整讓哪幾檔權重變了多少（2026-10-14）。

    Allocator 是純程式計算、不產生文字，D-Plan 的推論原本只能搬 Selector／Strategist
    的文字——10/13 練習 1605 推論寫「續抱原部位」，實際卻因半導體防禦輪動被加碼 363 張，
    推論與委託矛盾（比賽辦法：交易決策與交易行為不一致，抽檢記警告）。有了逐步紀錄，
    D-Plan 才能從實際決策反推原因。只記錄，不改變任何計算結果。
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
