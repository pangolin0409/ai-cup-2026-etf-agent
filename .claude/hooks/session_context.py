"""SessionStart hook：新 session／/clear 後，把上個 session 的進度帶進 context（#25）。

為什麼用 hook：/clear 之後新 session 不知道前面做了什麼，同一類 bug 會重複修。
SessionStart 的 stdout（exit 0）會被 Claude Code 加進 context，所以這裡只要印出來。

印出內容（總長控制在約 40 行）：
1. 最近 10 筆 commit
2. 未 commit 的改動（git status --short）
3. 最近 commit 提到的 issue，附最後一則留言（上個 session 的收工進度）
4. 距上次整理記憶超過 14 天時，提醒跑 /memory-tidy

任何子指令失敗（沒網路、gh 未登入）都安靜略過，hook 一律 exit 0，不擋 session。
"""

import json
import re
import subprocess
import sys
from datetime import date
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
MEMORY_DIR = Path.home() / ".claude/projects/-Users-gordonfang-Documents-GitHub-ai-agent-invest-profolio/memory"
LAST_TIDY_FILE = MEMORY_DIR / ".last_tidy"

RECENT_COMMIT_COUNT = 10
MAX_STATUS_LINES = 8          # 改動檔案太多時只列前幾個，避免擠掉 issue 進度
MAX_COMMENT_LINES = 12        # 最後一則留言只取開頭幾行（通常是「重點」區塊）
MEMORY_TIDY_INTERVAL_DAYS = 14  # 使用者要求每 1～2 週整理一次記憶
GIT_TIMEOUT_SECONDS = 3
GH_TIMEOUT_SECONDS = 5        # 沒網路時 gh 可能卡住，hook 要在數秒內結束

ISSUE_NUMBER_PATTERN = re.compile(r"\(#(\d+)\)")


def run_command(command: list[str], timeout_seconds: int) -> str:
    """執行指令並回傳 stdout；失敗或逾時回傳空字串。"""
    try:
        result = subprocess.run(
            command,
            cwd=PROJECT_ROOT,
            capture_output=True,
            text=True,
            timeout=timeout_seconds,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    return result.stdout.strip() if result.returncode == 0 else ""


def truncate_lines(text: str, max_lines: int) -> list[str]:
    lines = text.splitlines()
    if len(lines) <= max_lines:
        return lines
    hidden_count = len(lines) - max_lines
    return lines[:max_lines] + [f"…（還有 {hidden_count} 行）"]


def latest_issue_number(commit_log: str) -> int | None:
    """git log 由新到舊，第一個出現的 (#N) 就是最近在處理的 issue。"""
    for commit_line in commit_log.splitlines():
        match = ISSUE_NUMBER_PATTERN.search(commit_line)
        if match:
            return int(match.group(1))
    return None


def issue_progress_section(issue_number: int) -> list[str]:
    # 一定要 --json：純文字 gh issue view 經 rtk 代理會輸出空白
    raw_json = run_command(
        ["gh", "issue", "view", str(issue_number), "--json", "number,title,state,comments"],
        GH_TIMEOUT_SECONDS,
    )
    if not raw_json:
        return []
    try:
        issue = json.loads(raw_json)
    except json.JSONDecodeError:
        return []

    section = [f"## 最近的 issue：#{issue['number']} {issue['title']}（{issue['state']}）"]
    comments = issue.get("comments") or []
    if not comments:
        return section + ["（尚無留言）"]

    last_comment = comments[-1]
    comment_date = (last_comment.get("createdAt") or "")[:10]
    section.append(f"最後一則留言（{comment_date}）：")
    section += truncate_lines(last_comment.get("body", "").strip(), MAX_COMMENT_LINES)
    return section


def days_since_last_tidy(today: date) -> int | None:
    """回傳距上次整理記憶的天數；從沒整理過或檔案壞掉回傳 None。"""
    try:
        last_tidy_date = date.fromisoformat(LAST_TIDY_FILE.read_text().strip())
    except (OSError, ValueError):
        return None
    return (today - last_tidy_date).days


def memory_tidy_reminder(today: date) -> list[str]:
    elapsed_days = days_since_last_tidy(today)
    if elapsed_days is None:
        return ["尚未記錄過記憶整理日期，建議跑 /memory-tidy"]
    if elapsed_days > MEMORY_TIDY_INTERVAL_DAYS:
        return [f"距上次整理記憶 {elapsed_days} 天，建議跑 /memory-tidy"]
    return []


def build_context(session_source: str) -> list[str]:
    output = [f"# 上個 session 的進度（SessionStart: {session_source}，#25 hook 自動帶入）"]

    commit_log = run_command(["git", "log", "--oneline", f"-{RECENT_COMMIT_COUNT}"], GIT_TIMEOUT_SECONDS)
    if commit_log:
        output += [f"## 最近 {RECENT_COMMIT_COUNT} 筆 commit", *commit_log.splitlines()]

    # git 本身失敗時不印「（無）」，免得誤導成工作目錄是乾淨的
    if commit_log:
        working_tree_status = run_command(["git", "status", "--short"], GIT_TIMEOUT_SECONDS)
        output.append("## 未 commit 的改動")
        output += truncate_lines(working_tree_status, MAX_STATUS_LINES) if working_tree_status else ["（無）"]

    issue_number = latest_issue_number(commit_log)
    if issue_number is not None:
        output += issue_progress_section(issue_number)

    output += memory_tidy_reminder(date.today())
    return output


def main() -> int:
    try:
        hook_input = json.loads(sys.stdin.read() or "{}")
    except json.JSONDecodeError:
        hook_input = {}
    session_source = hook_input.get("source", "unknown")

    try:
        print("\n".join(build_context(session_source)))
    except Exception:  # noqa: BLE001 — hook 絕不能讓 session 開不起來
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
