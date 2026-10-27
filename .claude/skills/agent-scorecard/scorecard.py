"""/agent-scorecard 的計算核心：讀對話紀錄、git、GitHub issue，算出 AI agent 使用成效。

只看比例、不看總量：commit 數、程式行數、token 總量都不算成績（容易灌水）。
每個指標都配一個反制指標，單看一個會誤判。

用法：
  scorecard.py collect --days 30 [--end YYYY-MM-DD] --out logs/scorecard/x.json
  scorecard.py render --data x.json --narrative n.json --out x.html
"""

import argparse
import ast
import html
import json
import re
import statistics
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path
from string import Template

SKILL_DIR = Path(__file__).resolve().parent
REPO_ROOT = SKILL_DIR.parent.parent.parent

# API 等值單價（USD／百萬 token），來源：claude-api skill 價目表 2026-10-06。
# 月費制下這不是實付金額，只用來看「額度」的相對大小。
# cache 寫入：5 分鐘 TTL 是輸入價 1.25 倍、1 小時 TTL 是 2 倍。
PRICES = {
    "opus": {"in": 4.0, "out": 20.0, "read": 0.20},
    "sonnet": {"in": 2.0, "out": 10.0, "read": 0.20},
    "haiku": {"in": 0.10, "out": 0.50, "read": 0.01},
}

REWORK_DAYS = 7
LONG_FUNC_LINES = 50  # CLAUDE.md 硬規則：函數 ≤50 行
CLASS_LABEL_PREFIX = "類:"
DRIFT_MARK = "[Request interrupted"
REJECT_MARKS = ("doesn't want to proceed", "was rejected")
# 關單證據：pytest 結果、回放、淨值、或 Markdown 表格
EVIDENCE_RE = re.compile(r"\d+\s*passed|pytest|回放|淨值|^\s*\|.+\|\s*$", re.M)
ISSUE_REF_RE = re.compile(r"#(\d{1,4})\b")

# key → (標題, 組別, 越低越好?, 配對指標 key, 單位)
METRICS = {
    "rework_rate": ("返工率", "A", True, "evidence_rate", "%"),
    "recurrence": ("同類錯誤重現", "A", True, "rework_rate", "類"),
    "evidence_rate": ("驗收證據率", "A", False, "rework_rate", "%"),
    "tokens_per_issue": ("每張接受單的輸出 token", "B", True, "rework_rate", "k"),
    "lead_time_days": ("前置時間（中位數）", "B", True, "evidence_rate", "天"),
    "blast_radius": ("bug 修改爆炸半徑", "B", True, "rework_rate", "檔"),
    "drift_rate": ("走偏率", "C", True, "rework_rate", "%"),
    "focus": ("每 session 碰幾張單", "C", True, "lead_time_days", "張"),
    "long_func_rate": ("碰過的檔案中超長函數比例", "C", True, None, "%"),
}


def parse_time(s):
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(timezone.utc)


def price_of(model):
    for key, p in PRICES.items():
        if key in (model or ""):
            return p
    return None


def usage_cost(model, u):
    """單則 assistant 訊息的 API 等值成本（USD）；未知模型回 0。"""
    p = price_of(model)
    if p is None:
        return 0.0
    cc = u.get("cache_creation") or {}
    w1h = cc.get("ephemeral_1h_input_tokens", 0)
    w5m = cc.get("ephemeral_5m_input_tokens", u.get("cache_creation_input_tokens", 0) - w1h)
    total = (u.get("input_tokens", 0) * p["in"] + w5m * p["in"] * 1.25 + w1h * p["in"] * 2
             + u.get("cache_read_input_tokens", 0) * p["read"] + u.get("output_tokens", 0) * p["out"])
    return total / 1e6


def _user_prompt_text(content):
    """回傳使用者親手打的文字；工具結果、系統注入回 None。"""
    if isinstance(content, str):
        return None if content.startswith("<") and "command-name" not in content else content
    if any(b.get("type") == "tool_result" for b in content):
        return None
    texts = [b["text"] for b in content if b.get("type") == "text" and not b["text"].startswith("<")]
    return "\n".join(texts) or None


def _count_rejects(content):
    if not isinstance(content, list):
        return 0
    return sum(1 for b in content if b.get("type") == "tool_result"
               and any(m in json.dumps(b.get("content"), ensure_ascii=False) for m in REJECT_MARKS))


def parse_session(lines, count_prompts=True):
    """一個 session 的 jsonl → 統計；壞行數留在 bad_lines，不默默丟掉。"""
    s = {"times": [], "prompts": 0, "drift": 0, "out": 0, "cost": 0.0, "bad_lines": 0}
    seen = set()
    for line in lines:
        try:
            d = json.loads(line)
        except json.JSONDecodeError:
            s["bad_lines"] += 1
            continue
        if d.get("timestamp"):
            s["times"].append(parse_time(d["timestamp"]))
        if d.get("type") == "assistant":
            m = d.get("message", {})
            if m.get("id") in seen:
                continue
            seen.add(m.get("id"))
            u = m.get("usage") or {}
            s["out"] += u.get("output_tokens", 0)
            s["cost"] += usage_cost(m.get("model"), u)
        elif d.get("type") == "user" and count_prompts and not d.get("isMeta"):
            content = d.get("message", {}).get("content") or ""
            s["drift"] += _count_rejects(content)
            text = _user_prompt_text(content)
            if text and DRIFT_MARK in text:
                s["drift"] += 1
            elif text:
                s["prompts"] += 1
    return s


def load_sessions(transcript_dir):
    """主 session 算 prompt 與走偏；子代理只把 token 與成本加回母 session。"""
    sessions, bad = [], 0
    for f in sorted(Path(transcript_dir).glob("*.jsonl")):
        s = parse_session(f.read_text(encoding="utf-8").splitlines())
        for sub in (f.parent / f.stem / "subagents").glob("*.jsonl"):
            t = parse_session(sub.read_text(encoding="utf-8").splitlines(), count_prompts=False)
            s["out"] += t["out"]
            s["cost"] += t["cost"]
            bad += t["bad_lines"]
        bad += s["bad_lines"]
        if s["times"]:
            sessions.append({"id": f.stem[:8], "start": min(s["times"]), "end": max(s["times"]),
                             "prompts": s["prompts"], "drift": s["drift"], "out": s["out"], "cost": s["cost"]})
    return sessions, bad


def parse_git_log(text):
    """`git log --format=@%H%x09%aI%x09%s --name-only` 的輸出 → commit 清單。"""
    commits = []
    for line in text.splitlines():
        if line.startswith("@"):
            sha, when, subject = line[1:].split("\t", 2)
            commits.append({"sha": sha[:7], "time": parse_time(when), "subject": subject,
                            "issues": [int(n) for n in ISSUE_REF_RE.findall(subject)], "paths": []})
        elif commits and line.strip():
            commits[-1]["paths"].append(line.strip())
    for c in commits:
        c["files"] = len(c["paths"])
    return commits


def parse_issues(raw):
    """`gh issue list --json number,labels,createdAt,closedAt,comments` → issue 清單。"""
    return [{"number": i["number"], "labels": [lb["name"] for lb in i["labels"]],
             "created": parse_time(i["createdAt"]),
             "closed": parse_time(i["closedAt"]) if i.get("closedAt") else None,
             "comments": [(parse_time(c["createdAt"]), c.get("body", "")) for c in i.get("comments", [])]}
            for i in raw]


def _in(t, window):
    return t is not None and window[0] <= t < window[1]


def _ratio(n, d):
    return None if d == 0 else n / d


def _median(xs):
    return statistics.median(xs) if xs else None


def has_rework(issue, commits):
    """關單後 REWORK_DAYS 天內又有 commit 引用同一張單。"""
    limit = issue["closed"] + timedelta(days=REWORK_DAYS)
    return any(issue["number"] in c["issues"] and issue["closed"] < c["time"] <= limit for c in commits)


def has_evidence(issue):
    """關單前（含關單後 1 小時內補的）最後一則留言有測試或數字證據。"""
    before = [b for t, b in issue["comments"] if t <= issue["closed"] + timedelta(hours=1)]
    return bool(before) and bool(EVIDENCE_RE.search(before[-1]))


def recurrence_classes(issues, window):
    """window 內新開、同一個「類:」label 出現 ≥2 次的類別。"""
    classes = {}
    for i in issues:
        if _in(i["created"], window):
            for lb in i["labels"]:
                if lb.startswith(CLASS_LABEL_PREFIX):
                    classes.setdefault(lb, []).append(i["number"])
    return {k: sorted(v) for k, v in classes.items() if len(v) >= 2}


def session_focus(sessions, commits, window):
    """每個有 commit 的 session 碰了幾張不同的單（平均）。"""
    counts = []
    for s in sessions:
        if not _in(s["start"], window):
            continue
        refs = {n for c in commits if s["start"] <= c["time"] <= s["end"] for n in c["issues"]}
        if refs:
            counts.append(len(refs))
    return statistics.mean(counts) if counts else None


def compute_metrics(window, sessions, commits, issues):
    """單一時間窗的八個比例指標（超長函數另算，因為要讀檔案現況）。"""
    closed = [i for i in issues if _in(i["closed"], window)]
    bug_nums = {i["number"] for i in issues if "bug" in i["labels"]}
    win_sessions = [s for s in sessions if _in(s["start"], window)]
    prompts = sum(s["prompts"] for s in win_sessions)
    bug_files = [c["files"] for c in commits if _in(c["time"], window) and set(c["issues"]) & bug_nums]
    return {
        "rework_rate": _ratio(sum(has_rework(i, commits) for i in closed), len(closed)),
        "recurrence": len(recurrence_classes(issues, window)),
        "evidence_rate": _ratio(sum(has_evidence(i) for i in closed), len(closed)),
        "tokens_per_issue": _ratio(sum(s["out"] for s in win_sessions) / 1e3, len(closed)),
        "lead_time_days": _median([(i["closed"] - i["created"]).total_seconds() / 86400 for i in closed]),
        "blast_radius": _median(bug_files),
        "drift_rate": _ratio(sum(s["drift"] for s in win_sessions), prompts),
        "focus": session_focus(sessions, commits, window),
        "_closed": len(closed),
        "_cost_usd": sum(s["cost"] for s in win_sessions),
        "_sessions": len(win_sessions),
    }


def long_function_rate(sources):
    """原始碼清單 → (超長函數數, 函數總數)；語法錯誤的檔跳過並回報檔名。"""
    long_n = total = 0
    errors = []
    for name, src in sources:
        try:
            tree = ast.parse(src)
        except SyntaxError as e:
            errors.append(f"{name}: {e.msg}")
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                total += 1
                long_n += (node.end_lineno - node.lineno + 1) > LONG_FUNC_LINES
    return long_n, total, errors


def _run(cmd):
    return subprocess.run(cmd, cwd=REPO_ROOT, check=True, capture_output=True, text=True).stdout


def default_transcript_dir():
    return Path.home() / ".claude" / "projects" / re.sub(r"[^A-Za-z0-9]", "-", str(REPO_ROOT))


def build_report(end, days, sessions, commits, issues, read_source):
    """本期、上期、每週趨勢一起算；read_source(path) 回傳檔案內容或 None。"""
    cur = (end - timedelta(days=days), end)
    prev = (cur[0] - timedelta(days=days), cur[0])
    weeks = [(end - timedelta(days=7 * (k + 1)), end - timedelta(days=7 * k)) for k in reversed(range(4))]
    now, before = compute_metrics(cur, sessions, commits, issues), compute_metrics(prev, sessions, commits, issues)
    series = [compute_metrics(w, sessions, commits, issues) for w in weeks]
    touched = sorted({p for c in commits if _in(c["time"], cur) for p in c["paths"] if p.endswith(".py")})
    sources = [(p, src) for p in touched if (src := read_source(p)) is not None]
    long_n, total, syntax_errors = long_function_rate(sources)
    now["long_func_rate"] = _ratio(long_n, total)
    metrics = {k: {"title": t, "group": g, "lower_better": lb, "pair": pair, "unit": unit,
                   "cur": now.get(k), "prev": before.get(k), "series": [w.get(k) for w in series]}
               for k, (t, g, lb, pair, unit) in METRICS.items()}
    fmt = "%Y-%m-%d"
    return {"window": [cur[0].strftime(fmt), cur[1].strftime(fmt)],
            "prev_window": [prev[0].strftime(fmt), prev[1].strftime(fmt)],
            "metrics": metrics, "recurrence_classes": recurrence_classes(issues, cur),
            "context": {k: {"cur": now[k], "prev": before[k]} for k in ("_closed", "_cost_usd", "_sessions")},
            "long_func": {"long": long_n, "total": total, "files": len(sources)},
            "warnings": [f"語法錯誤跳過：{e}" for e in syntax_errors]}


def collect(args):
    end = (datetime.strptime(args.end, "%Y-%m-%d").replace(tzinfo=timezone.utc) + timedelta(days=1)
           if args.end else datetime.now(timezone.utc))
    sessions, bad = load_sessions(args.transcripts or default_transcript_dir())
    commits = parse_git_log(_run(["git", "log", "--no-merges", "--format=@%H%x09%aI%x09%s", "--name-only"]))
    issues = parse_issues(json.loads(_run(["gh", "issue", "list", "--state", "all", "--limit", "1000",
                                           "--json", "number,labels,createdAt,closedAt,comments"])))

    def read_source(p):
        f = REPO_ROOT / p
        return f.read_text(encoding="utf-8") if f.exists() else None

    report = build_report(end, args.days, sessions, commits, issues, read_source)
    if bad:
        report["warnings"].append(f"對話紀錄有 {bad} 行不是合法 JSON，已略過")
    if not any(lb.startswith(CLASS_LABEL_PREFIX) for i in issues for lb in i["labels"]):
        report["warnings"].append(f"沒有任何 issue 標「{CLASS_LABEL_PREFIX}」label，同類錯誤重現恆為 0")
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=1, default=str), encoding="utf-8")
    print(out)


def fmt_value(v, unit):
    if v is None:
        return "—"
    if unit == "%":
        return f"{v * 100:.1f}%"
    if unit == "k":
        return f"{v:.0f}k"
    return f"{v:.1f}{unit}" if isinstance(v, float) else f"{v}{unit}"


def trend_class(m):
    """好壞，不是升降：越低越好的指標下降顯示 good。"""
    if m["cur"] is None or m["prev"] is None or m["cur"] == m["prev"]:
        return "flat"
    better = (m["cur"] < m["prev"]) == m["lower_better"]
    return "good" if better else "bad"


def sparkline(values, w=96, h=24):
    pts = [(i, v) for i, v in enumerate(values) if v is not None]
    if len(pts) < 2:
        return ""
    lo, hi = min(v for _, v in pts), max(v for _, v in pts)
    span = (hi - lo) or 1
    step = w / (len(values) - 1)
    coords = " ".join(f"{i * step:.1f},{h - 2 - (v - lo) / span * (h - 4):.1f}" for i, v in pts)
    return f'<svg class="spark" viewBox="0 0 {w} {h}" aria-hidden="true"><polyline points="{coords}"/></svg>'


def render_card(key, m, metrics):
    arrow = {"good": "▼" if m["lower_better"] else "▲", "bad": "▲" if m["lower_better"] else "▼", "flat": "＝"}
    pair = metrics.get(m["pair"]) if m["pair"] else None
    pair_html = (f'<div class="pair">配對：{html.escape(pair["title"])} {fmt_value(pair["cur"], pair["unit"])}</div>'
                 if pair else "")
    t = trend_class(m)
    return (f'<div class="card"><div class="label">{html.escape(m["title"])}</div>'
            f'<div class="value">{fmt_value(m["cur"], m["unit"])} <span class="trend {t}">{arrow[t]}</span></div>'
            f'<div class="prev">上期 {fmt_value(m["prev"], m["unit"])}</div>{pair_html}'
            f'{sparkline(m["series"])}</div>')


def render(args):
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    narr = json.loads(Path(args.narrative).read_text(encoding="utf-8"))
    names = {"A": "A 品質：做出來的撐不撐得住", "B": "B 效率：花多少換到一張接受單", "C": "C 協作：溝通準不準"}
    groups = []
    for g, name in names.items():
        cards = "".join(render_card(k, m, data["metrics"]) for k, m in data["metrics"].items() if m["group"] == g)
        note = html.escape(narr.get("groups", {}).get(g, ""))
        groups.append(f'<section><h2>{name}</h2><p class="note">{note}</p><div class="cards">{cards}</div></section>')
    rec = "".join(f"<li><b>{html.escape(k)}</b>：{'、'.join(f'#{n}' for n in v)}</li>"
                  for k, v in data["recurrence_classes"].items()) or "<li>本期沒有同類錯誤重現</li>"
    notes = "".join(f"<li>{html.escape(n)}</li>" for n in narr.get("notes", []) + data["warnings"])
    ctx = data["context"]
    page = Template((SKILL_DIR / "template.html").read_text(encoding="utf-8")).substitute(
        window=f'{data["window"][0]} – {data["window"][1]}', prev=f'{data["prev_window"][0]} – {data["prev_window"][1]}',
        headline=html.escape(narr.get("headline", "")), groups="".join(groups), recurrence=rec, notes=notes,
        closed=ctx["_closed"]["cur"], sessions=ctx["_sessions"]["cur"], cost=f'{ctx["_cost_usd"]["cur"]:.0f}')
    Path(args.out).write_text(page, encoding="utf-8")
    print(args.out)


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("collect")
    c.add_argument("--days", type=int, default=30)
    c.add_argument("--end", help="結束日（含），預設現在")
    c.add_argument("--transcripts", help="對話紀錄資料夾，預設依 repo 路徑推算")
    c.add_argument("--out", required=True)
    r = sub.add_parser("render")
    r.add_argument("--data", required=True)
    r.add_argument("--narrative", required=True)
    r.add_argument("--out", required=True)
    args = p.parse_args()
    collect(args) if args.cmd == "collect" else render(args)


if __name__ == "__main__":
    main()
