"""
日誌系統

對應 dev_requirement.txt 第 6.2 節。每次執行 main.py 會建立一個
PipelineLogger 實例，累積這一天所有事件，最後一次寫成
logs/daily_log_{date}.json。
"""

import json

from config import settings
from utils.state_manager import now_iso


class PipelineLogger:
    def __init__(self, date: str) -> None:
        self.date = date
        self.events: list[dict] = []

    def log_pipeline_start(self, date: str) -> None:
        self.events.append({"timestamp": now_iso(), "type": "PIPELINE_START", "date": date})

    def log_agent_execution(self, agent_name: str, input_size: int, output: dict) -> None:
        self.events.append(
            {
                "timestamp": now_iso(),
                "type": "AGENT_EXECUTION",
                "agent": agent_name,
                "input_size": input_size,
                "output_summary": self._summarize(output),
            }
        )

    def log_feedback(self, from_agent: str, to_agent: str, attempt: int, issue: str) -> None:
        self.events.append(
            {
                "timestamp": now_iso(),
                "type": "FEEDBACK",
                "from": from_agent,
                "to": to_agent,
                "attempt": attempt,
                "issue": issue,
            }
        )

    def log_error(self, agent_name: str, error: str) -> None:
        self.events.append(
            {"timestamp": now_iso(), "type": "ERROR", "agent": agent_name, "error": error}
        )

    def log_final_decision(self, decision: str, report_path: str) -> None:
        self.events.append(
            {
                "timestamp": now_iso(),
                "type": "FINAL_DECISION",
                "decision": decision,
                "report_path": report_path,
            }
        )

    def save_daily_log(self, date: str) -> str:
        """保存當日完整日誌，回傳寫入的檔案路徑。"""

        settings.LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = settings.LOGS_DIR / f"daily_log_{date}.json"
        with open(log_path, "w", encoding="utf-8") as f:
            json.dump({"date": date, "events": self.events}, f, ensure_ascii=False, indent=2)
        return str(log_path)

    @staticmethod
    def _summarize(output: dict, max_keys: int = 10) -> dict:
        """避免把整個大型輸出塞進日誌，只留前幾個 key 當摘要。"""

        if not isinstance(output, dict):
            return {"value": str(output)[:200]}
        keys = list(output.keys())[:max_keys]
        return {k: output[k] for k in keys}
