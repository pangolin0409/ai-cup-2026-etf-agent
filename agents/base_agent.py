"""
Agent 基類

對應 dev_requirement.txt 第 4.2 節的 Agent 介面：
    輸入：PipelineState
    輸出：更新的 State 欄位（dict）
    異常處理：記錄錯誤並繼續，不讓單一 Agent 的例外中斷整條 pipeline

7 個 Agent 大多數是「確定性規則運算」（Selector / Allocator / Risk Checker /
Compliance Checker / Meta Agent 的決策邏輯），只有 Strategist 的信心度敘述、
Meta Agent 的報告書開頭摘要，會視情況呼叫 Gemini（見 utils/gemini_client.py）。
所以這裡的 BaseAgent 不強制要求每個 Agent 都持有 LLM client，只提供共用的
錯誤處理與日誌鉤子。
"""

from abc import ABC, abstractmethod

from utils.state_manager import PipelineState


class AgentExecutionError(Exception):
    """Agent 執行失敗時拋出，攜帶 agent 名稱方便上層記錄。"""

    def __init__(self, agent_name: str, message: str) -> None:
        self.agent_name = agent_name
        super().__init__(f"[{agent_name}] {message}")


class BaseAgent(ABC):
    name: str = "base_agent"

    @abstractmethod
    def run(self, state: PipelineState) -> dict:
        """執行 Agent 邏輯，回傳要更新進 state 的欄位（不是整個 state）。"""

    def __call__(self, state: PipelineState) -> dict:
        try:
            return self.run(state)
        except Exception as exc:  # noqa: BLE001 - 統一包裝，讓 orchestrator 決定要不要降級
            error_message = f"{self.name} 執行失敗：{exc}"
            existing_errors = list(state.get("errors", []))
            existing_errors.append(error_message)
            return {"errors": existing_errors}
