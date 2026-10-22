"""--mode 決定測試／正式（#33）：要在 import settings 之前設好，.env 的 TEST_MODE 蓋不過指令。

每個情境開新的 Python 行程，因為 settings 在 import 當下就把路徑定了。
"""

import os
import subprocess
import sys

import pytest

from conftest import PROJECT_ROOT

PROBE = (
    "import sys; sys.argv = ['probe'] + sys.argv[1:];"
    "from config.run_mode import apply_mode_from_argv; apply_mode_from_argv();"
    "from config import settings;"
    "print(settings.TEST_MODE, settings.COMPETITION_START, settings.REPORTS_DIR.name)"
)


def _run_probe(args: list[str], env_test_mode: str) -> subprocess.CompletedProcess:
    env = {**os.environ, "TEST_MODE": env_test_mode}
    env.pop("COMPETITION_START", None)
    return subprocess.run(
        [sys.executable, "-c", PROBE, *args], cwd=PROJECT_ROOT, env=env, capture_output=True, text=True, timeout=60
    )


# MODE-01: ★ --mode 蓋過環境變數：test → 測試目錄、開賽日 10/21；formal → 正式目錄、10/27
@pytest.mark.parametrize(
    "args, env_test_mode, expected",
    [
        (["--mode", "test"], "false", "True 2026-10-21 test"),
        (["--mode", "formal"], "true", "False 2026-10-27 reports"),
    ],
)
def test_mode01_cli_mode_overrides_environment(args, env_test_mode, expected):
    result = _run_probe(args, env_test_mode)
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == expected


# MODE-02: ★ 沒帶 --mode 就報錯結束，不會默默用預設模式
def test_mode02_missing_mode_exits():
    result = _run_probe([], "true")
    assert result.returncode == 2
    assert "--mode" in result.stderr


# MODE-03: settings 已經 import 過才呼叫，路徑已經定了，直接拋錯
def test_mode03_apply_after_settings_import_raises():
    from config import settings  # noqa: F401 - 確保已 import
    from config.run_mode import apply_mode_from_argv

    with pytest.raises(RuntimeError, match="之前呼叫"):
        apply_mode_from_argv(["--mode", "test"])
