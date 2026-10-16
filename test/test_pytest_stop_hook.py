"""#8 Stop hook（.claude/hooks/pytest_on_stop.py）的判斷邏輯。

只測純函數，不在測試裡真的跑 pytest 或 git。
"""

import importlib.util
from pathlib import Path

HOOK_PATH = Path(__file__).resolve().parent.parent / ".claude" / "hooks" / "pytest_on_stop.py"
hook_spec = importlib.util.spec_from_file_location("pytest_on_stop", HOOK_PATH)
pytest_on_stop = importlib.util.module_from_spec(hook_spec)
hook_spec.loader.exec_module(pytest_on_stop)


# HOOK-01: 沒有 .py 改動就不跑
def test_hook01_no_python_changes_skips():
    assert pytest_on_stop.should_run_tests("", "") is False
    assert pytest_on_stop.should_run_tests("", "abc") is False


# HOOK-02: 改動跟上次通過時相同（已驗證過）就不跑
def test_hook02_already_verified_changes_skip():
    assert pytest_on_stop.should_run_tests("abc", "abc") is False


# HOOK-03: 有新的 .py 改動就跑
def test_hook03_new_changes_run():
    assert pytest_on_stop.should_run_tests("abc", "") is True
    assert pytest_on_stop.should_run_tests("def", "abc") is True


# HOOK-04: 失敗時第一次擋回給 Claude，已擋過就只提醒使用者（避免無限迴圈）
def test_hook04_block_only_once_per_turn():
    assert pytest_on_stop.decide_on_failure(already_blocked_this_turn=False) == "block"
    assert pytest_on_stop.decide_on_failure(already_blocked_this_turn=True) == "warn_user"


# HOOK-05: 失敗輸出只保留最後幾行
def test_hook05_tail_lines_keeps_last_lines():
    text = "\n".join(f"line{index}" for index in range(10))
    assert pytest_on_stop.tail_lines(text, 3) == "line7\nline8\nline9"
