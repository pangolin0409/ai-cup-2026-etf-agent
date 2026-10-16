"""Stop hook：回合結束前，若 .py 有改動就跑全套 pytest（#8）。

為什麼用 hook：CLAUDE.md 只能「拜託」Claude 記得跑測試，hook 由 Claude Code 強制執行。

流程：
1. 算出目前所有未 commit 的 .py 改動指紋；跟上次「測試通過」時一樣就跳過
   （只改 data/、文件，或上回合已驗證過的改動，不必重跑）。
2. 跑全套 pytest（profolio 環境）。
3. 通過：記下指紋。
   失敗且本回合還沒擋過：exit 2，把錯誤丟回給 Claude 修。
   失敗且已經擋過一次：不再擋（避免無限迴圈），改用 systemMessage 提醒使用者。
"""

import hashlib
import json
import subprocess
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PROFOLIO_PYTHON = "/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3"
FAILURE_OUTPUT_TAIL_LINES = 60  # 只回傳 pytest 輸出最後幾行，避免塞爆對話


def run_git(*args: str) -> str:
    result = subprocess.run(
        ["git", *args], cwd=PROJECT_ROOT, capture_output=True, text=True, check=True
    )
    return result.stdout


def python_changes_fingerprint() -> str:
    """回傳未 commit 的 .py 改動指紋；沒有任何改動回傳空字串。

    指紋 = 對 HEAD 的 diff + 未追蹤 .py 檔的內容，任一處改動指紋就會變。
    """
    tracked_diff = run_git("diff", "HEAD", "--", "*.py")
    untracked_files = run_git(
        "ls-files", "--others", "--exclude-standard", "--", "*.py"
    ).split()
    if not tracked_diff and not untracked_files:
        return ""

    hasher = hashlib.sha256(tracked_diff.encode())
    for relative_path in sorted(untracked_files):
        hasher.update(relative_path.encode())
        hasher.update((PROJECT_ROOT / relative_path).read_bytes())
    return hasher.hexdigest()


def last_pass_record_path() -> Path:
    # 放在 .git/ 裡：每個 clone 各自記錄，也不用改 .gitignore
    git_dir = run_git("rev-parse", "--absolute-git-dir").strip()
    return Path(git_dir) / "claude_pytest_last_pass"


def should_run_tests(current_fingerprint: str, last_pass_fingerprint: str) -> bool:
    has_python_changes = current_fingerprint != ""
    already_verified = current_fingerprint == last_pass_fingerprint
    return has_python_changes and not already_verified


def decide_on_failure(already_blocked_this_turn: bool) -> str:
    """測試失敗時的處置：'block'（丟回給 Claude 修）或 'warn_user'（只提醒使用者）。"""
    return "warn_user" if already_blocked_this_turn else "block"


def run_pytest() -> subprocess.CompletedProcess:
    return subprocess.run(
        [PROFOLIO_PYTHON, "-m", "pytest", "-q", "--tb=short", "-p", "no:cacheprovider"],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
    )


def tail_lines(text: str, line_count: int) -> str:
    return "\n".join(text.strip().splitlines()[-line_count:])


def main() -> int:
    hook_input = json.loads(sys.stdin.read() or "{}")
    already_blocked_this_turn = bool(hook_input.get("stop_hook_active", False))

    record_path = last_pass_record_path()
    current_fingerprint = python_changes_fingerprint()
    last_pass_fingerprint = record_path.read_text().strip() if record_path.exists() else ""
    if not should_run_tests(current_fingerprint, last_pass_fingerprint):
        return 0

    pytest_result = run_pytest()
    if pytest_result.returncode == 0:
        record_path.write_text(current_fingerprint)
        return 0

    failure_summary = tail_lines(pytest_result.stdout + pytest_result.stderr, FAILURE_OUTPUT_TAIL_LINES)
    if decide_on_failure(already_blocked_this_turn) == "block":
        print(f"pytest 失敗（#8 hook），請修正後再結束回合：\n{failure_summary}", file=sys.stderr)
        return 2

    print(json.dumps({"systemMessage": "⚠️ pytest 仍然失敗（#8 hook 已擋過一次，不再擋）。請檢查測試。"}))
    return 0


if __name__ == "__main__":
    sys.exit(main())
