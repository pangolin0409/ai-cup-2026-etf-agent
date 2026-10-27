"""/agent-scorecard（.claude/skills/agent-scorecard/scorecard.py）的指標公式。

只測純函數，輸入全部手寫，不讀真實對話紀錄、不跑 git／gh。
"""

import importlib.util
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / ".claude" / "skills" / "agent-scorecard" / "scorecard.py"
spec = importlib.util.spec_from_file_location("scorecard", SCRIPT)
sc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sc)

UTC = timezone.utc


def T(day, hour=0):
    return datetime(2026, 10, day, hour, tzinfo=UTC)


def issue(number, created, closed=None, labels=(), comments=()):
    return {"number": number, "labels": list(labels), "created": created, "closed": closed,
            "comments": list(comments)}


def commit(time, issues, files=1, paths=()):
    return {"sha": "x", "time": time, "subject": "", "issues": list(issues), "files": files, "paths": list(paths)}


# SCR-01: API 等值成本：Opus 5.5，1h cache 寫 1M、讀 10M、輸出 1M
# 手算：1×4×2 + 10×0.20 + 1×20 = 8 + 2 + 20 = 30 USD
def test_scr01_usage_cost_opus_1h_cache():
    u = {"input_tokens": 0, "cache_creation_input_tokens": 1_000_000, "cache_read_input_tokens": 10_000_000,
         "output_tokens": 1_000_000, "cache_creation": {"ephemeral_1h_input_tokens": 1_000_000}}
    assert sc.usage_cost("claude-opus-5-5", u) == pytest.approx(30.0)


# SCR-02: 5 分鐘 cache 寫入是 1.25 倍；未知模型算 0
# 手算：Sonnet 寫 1M × 2 × 1.25 = 2.5 USD
def test_scr02_usage_cost_5m_cache_and_unknown_model():
    u = {"cache_creation_input_tokens": 1_000_000}
    assert sc.usage_cost("claude-sonnet-5", u) == pytest.approx(2.5)
    assert sc.usage_cost("<synthetic>", {"output_tokens": 999}) == 0.0


# SCR-03: session 解析：同一則 assistant 訊息拆成多行只算一次；中斷、被拒算走偏；壞行留數量
def test_scr03_parse_session_counts():
    a = {"type": "assistant", "timestamp": "2026-10-20T01:00:00Z",
         "message": {"id": "m1", "model": "claude-opus-5-5", "usage": {"output_tokens": 100}}}
    lines = [
        json.dumps({"type": "user", "timestamp": "2026-10-20T00:00:00Z", "message": {"content": "幫我修 bug"}}),
        json.dumps(a), json.dumps(a),
        json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "[Request interrupted by user]"}]}}),
        json.dumps({"type": "user", "message": {"content": [
            {"type": "tool_result", "content": "The user doesn't want to proceed with this tool use."}]}}),
        json.dumps({"type": "user", "message": {"content": "<system-reminder>注入</system-reminder>"}}),
        json.dumps({"type": "user", "message": {"content": [{"type": "text", "text": "改用表格"}]}}),
        "{壞掉的行",
    ]
    s = sc.parse_session(lines)
    assert (s["prompts"], s["drift"], s["out"], s["bad_lines"]) == (2, 2, 100, 1)


# SCR-04: git log 解析：檔名數就是改動檔數，主旨抓 issue 編號
def test_scr04_parse_git_log():
    text = ("@abcdef1234\t2026-10-26T16:29:37+08:00\t清理 (#32)\n\na.py\nb.py\n"
            "@1234567890\t2026-10-23T20:30:19+08:00\t修 (#36)(#30)\n\nc.py\n")
    c = sc.parse_git_log(text)
    assert [(x["sha"], x["files"], x["issues"]) for x in c] == [("abcdef1", 2, [32]), ("1234567", 1, [36, 30])]
    assert c[0]["time"] == datetime(2026, 10, 26, 8, 29, 37, tzinfo=UTC)


# SCR-05: 返工：關單後第 7 天內的 commit 算，第 8 天、關單前的不算
def test_scr05_rework_window():
    i = issue(5, T(1), closed=T(10))
    assert sc.has_rework(i, [commit(T(17), [5])]) is True
    assert sc.has_rework(i, [commit(T(18), [5])]) is False
    assert sc.has_rework(i, [commit(T(9), [5]), commit(T(12), [6])]) is False


# SCR-06: 驗收證據：看關單前最後一則留言；關單後 1 小時內補的也算
def test_scr06_evidence():
    closed = T(10, 12)
    with_test = issue(1, T(1), closed, comments=[(T(10, 11), "完整 pytest 633 passed")])
    late_ok = issue(2, T(1), closed, comments=[(T(10, 12) + timedelta(minutes=30), "| 指標 | 值 |")])
    old_only = issue(3, T(1), closed, comments=[(T(9), "633 passed"), (T(10, 11), "改好了")])
    none = issue(4, T(1), closed)
    assert [sc.has_evidence(i) for i in (with_test, late_ok, old_only, none)] == [True, True, False, False]


# SCR-07: 同類錯誤：本期新開、同一個「類:」label ≥2 張才算重現
def test_scr07_recurrence_classes():
    issues = [issue(30, T(18), labels=["bug", "類:LLM校正"]), issue(36, T(23), labels=["類:LLM校正"]),
              issue(25, T(17), labels=["類:記憶"]), issue(6, T(1), labels=["類:記憶"])]
    assert sc.recurrence_classes(issues, (T(15), T(28))) == {"類:LLM校正": [30, 36]}


# SCR-08: 單一時間窗的指標，手算：
# 關單 2 張（#1、#2）；#1 關單後 3 天又有 commit → 返工率 1/2
# 前置時間 (4 天, 2 天) → 中位數 3；輸出 token 3000 ÷ 2 張 = 1.5k
# bug 單 commit 改 4、2 檔 → 中位數 3；走偏 1 ÷ prompt 10 = 10%
def test_scr08_compute_metrics_hand_calc():
    window = (T(10), T(20))
    issues = [issue(1, T(10), closed=T(14), labels=["bug"]), issue(2, T(12), closed=T(14)), issue(3, T(11))]
    commits = [commit(T(13), [1], files=4), commit(T(17), [1], files=2), commit(T(13), [2], files=9)]
    sessions = [{"start": T(12), "end": T(14), "prompts": 10, "drift": 1, "out": 3000, "cost": 1.0}]
    m = sc.compute_metrics(window, sessions, commits, issues)
    assert m["rework_rate"] == pytest.approx(0.5)
    assert m["lead_time_days"] == pytest.approx(3.0)
    assert m["tokens_per_issue"] == pytest.approx(1.5)
    assert m["blast_radius"] == 3
    assert m["drift_rate"] == pytest.approx(0.1)
    assert m["focus"] == 2  # session 內有 #1、#2 兩張單的 commit
    assert m["_closed"] == 2


# SCR-09: 沒有資料的指標回 None，不回 0（0 會被誤讀成「很好」）
def test_scr09_empty_window_is_none():
    m = sc.compute_metrics((T(1), T(2)), [], [], [])
    assert m["rework_rate"] is None and m["drift_rate"] is None and m["tokens_per_issue"] is None


# SCR-10: 超長函數：51 行算超長、50 行不算；語法錯誤的檔回報檔名
def test_scr10_long_function_rate():
    def func(name, n):
        return f"def {name}():\n" + "    x = 1\n" * (n - 1)
    long_n, total, errors = sc.long_function_rate([("a.py", func("f", 51) + func("g", 50)), ("b.py", "def (:")])
    assert (long_n, total) == (1, 2)
    assert errors and errors[0].startswith("b.py")


# SCR-11: 趨勢顏色看好壞：越低越好的指標下降是 good
def test_scr11_trend_class():
    assert sc.trend_class({"cur": 0.1, "prev": 0.2, "lower_better": True}) == "good"
    assert sc.trend_class({"cur": 0.1, "prev": 0.2, "lower_better": False}) == "bad"
    assert sc.trend_class({"cur": None, "prev": 0.2, "lower_better": True}) == "flat"
