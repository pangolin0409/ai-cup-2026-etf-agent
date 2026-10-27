---
name: agent-scorecard
description: AI agent 使用成效成績單：讀本機對話紀錄、git、GitHub issue，算返工率、驗收證據率、走偏率等比例指標，本期對上期，產出 HTML。只看比例不看總量。用法：/agent-scorecard（近 30 天）、/agent-scorecard 14（近 14 天）。
argument-hint: "[N 天]"
disable-model-invocation: true
---

# /agent-scorecard：AI agent 使用成效成績單

參數：`$ARGUMENTS`

**成績單＝看「做出來的東西撐不撐得住」，不看做了多少。**

只在使用者輸入 `/agent-scorecard` 時執行。只給使用者自己看：**不 commit、不貼 issue、不發布**。

Python 一律用 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。下面用 `$PY` 代表這個路徑、`$S` 代表 `.claude/skills/agent-scorecard`。

## 原則

| 原則 | 做法 |
|---|---|
| **不算虛榮指標** | commit 數、程式行數、token 總量、session 數都不當成績 |
| **每個指標配反制指標** | 例：每單 token 降了，要同時看返工率有沒有升 |
| **數字來自腳本** | Claude 只寫判讀，不自己算、不補數字 |

## 1. 解析參數

- 空白：近 30 天。
- 正整數 N：近 N 天。
- 其他：停下來問使用者。

## 2. 跑腳本算數字

```bash
$PY $S/scorecard.py collect --days {N} --out logs/scorecard/{今天}.json
```

- 失敗（例：`gh` 沒登入）：**停下來回報錯誤原文**，不要改用估算。
- `warnings` 有內容：照實寫進第 4 步的 `notes`。

## 3. 檢查 bug 分類

同類錯誤重現靠 issue 上的 `類:` label（例：`類:記憶`、`類:LLM校正`）。

1. 列出本期新開、標 `bug` 或 `策略`、但沒有 `類:` label 的 issue。
2. 有的話：提出分類建議（沿用既有類別優先），**等使用者確認**才執行 `gh issue edit {N} --add-label`。
3. 改過 label 就重跑第 2 步。

## 4. 寫判讀

讀 JSON，寫 `logs/scorecard/{今天}_narrative.json`：

```json
{"headline": "一句結論", "groups": {"A": "一句", "B": "一句", "C": "一句"}, "notes": ["補充"]}
```

| 規則 | 為什麼 |
|---|---|
| 每句 ≤20 字，只引用 JSON 裡有的數字 | 符合回報法度；避免 LLM 自己算錯 |
| 主指標變好、配對指標變差，要點明 | 例：「token 降，但返工率升」才是真結論 |
| 有 `recurrence_classes`：寫「第幾次、建議停手找框架」 | CLAUDE.md 工作原則 3 |
| 數值是 `null`：寫「資料不足」，不要寫成 0 | 0 會被誤讀成很好 |

## 5. 產出 HTML

```bash
$PY $S/scorecard.py render --data logs/scorecard/{今天}.json \
  --narrative logs/scorecard/{今天}_narrative.json --out logs/scorecard/{今天}.html
open logs/scorecard/{今天}.html
```

## 6. 回報

照回報法度：重點 → 要檢核的事 → 需要你決定。

- **重點**：headline 加上變好、變差各一項。
- **要檢核的事**：配對指標互相矛盾的地方、同類錯誤重現。
- 附上 HTML 路徑。

## 指標口徑

| 組 | 指標 | 定義 |
|---|---|---|
| A 品質 | 返工率 | 本期關的單，關單後 7 天內又有 commit 引用 |
| A 品質 | 同類錯誤重現 | 本期新開、同一個 `類:` label ≥2 張的類別數 |
| A 品質 | 驗收證據率 | 關單前最後一則留言含 pytest 結果、回放、淨值或表格 |

| 組 | 指標 | 定義 |
|---|---|---|
| B 效率 | 每張接受單的輸出 token | 本期 session 輸出 token ÷ 本期關單數 |
| B 效率 | 前置時間 | 開單到關單的中位天數 |
| B 效率 | bug 修改爆炸半徑 | 引用 `bug` 單的 commit 改幾檔（中位數） |

| 組 | 指標 | 定義 |
|---|---|---|
| C 協作 | 走偏率 | （中斷＋被拒的工具請求）÷ 使用者訊息數 |
| C 協作 | 每 session 碰幾張單 | session 期間 commit 引用的不同 issue 數（平均） |
| C 協作 | 超長函數比例 | 本期碰過的 `.py` 檔中，>50 行的函數占比（含既有違規） |

- 「接受單」＝已關閉的 issue。依 `docs/issue_rules.md`，使用者確認才關。
- API 等值成本只表示額度大小；月費制下**不是實付金額**。
