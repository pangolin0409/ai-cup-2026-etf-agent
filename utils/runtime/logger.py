"""
日誌系統

每次執行 main.py 會建立一個
PipelineLogger 實例，累積這一天所有事件，最後一次寫成
logs/daily_log_{date}.json。
"""

import json

from config import settings
from utils.runtime.state_manager import now_iso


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


class RunEventLog:
    """每晚作業的統一異常事件檔 logs/events/{作業日}.jsonl（#21）。

    作業日＝當晚結算的交易日 T：settle.py（結算 T）與 main.py（寫 T+1 的 D-Plan）寫同一個檔。
    每筆事件當下就追加一行，不像 PipelineLogger 等到最後才寫——程式中途失敗也留得下紀錄；
    有 RUN_START 沒有對應的 RUN_END，就代表那次執行中途掛了。
    事件內容（stage／severity／code）由 utils/runtime/run_events.py 產生。
    """

    def __init__(self, work_date: str, program: str) -> None:
        self.work_date = work_date
        self.program = program
        self.path = settings.EVENTS_DIR / f"{work_date}.jsonl"

    def record(self, event: dict) -> None:
        line = {"timestamp": now_iso(), "program": self.program, **event}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as f:
            f.write(json.dumps(line, ensure_ascii=False, default=str) + "\n")

    def record_all(self, events: list[dict]) -> None:
        for event in events:
            self.record(event)

    def run_start(self, arguments: dict) -> None:
        self.record(
            {"stage": "run", "severity": "info", "code": "RUN_START", "message": f"{self.program} 開始執行", "detail": arguments}
        )

    def run_end(self, exit_code: int) -> None:
        succeeded = exit_code == 0
        self.record(
            {
                "stage": "run",
                "severity": "info" if succeeded else "fatal",
                "code": "RUN_END",
                "message": f"{self.program} {'執行完成' if succeeded else '執行失敗'}（exit {exit_code}）",
                "detail": {"exit_code": exit_code},
            }
        )
