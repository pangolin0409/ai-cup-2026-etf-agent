---
name: memory-tidy
description: 整理 auto-memory：讀記憶目錄所有筆記，找出已過時、已被 repo 文件或 issue 涵蓋、重複的條目，提出合併／刪除／保留建議，經使用者確認才改，最後更新 MEMORY.md 索引與 .last_tidy 日期。建議每 1～2 週跑一次（SessionStart hook 超過 14 天會提醒）。
disable-model-invocation: true
---

# /memory-tidy：整理 auto-memory

**目的：記憶只留尚未成熟的想法；已定案的移交 repo 文件，過時的刪掉。**

背景見 #25。SessionStart hook（`.claude/hooks/session_context.py`）超過 14 天會提醒。

- **確認才改**：沒有使用者同意，不刪、不改任何記憶檔。
- **只動記憶目錄**：不改 `CLAUDE.md`、`CONTEXT.md`、`docs/`；要搬過去的內容只提建議。

記憶目錄（下稱 `$MEM`）：

```
~/.claude/projects/-Users-gordonfang-Documents-GitHub-ai-agent-invest-profolio/memory
```

## 1. 讀記憶（唯讀）

```bash
ls -la "$MEM"
cat "$MEM"/MEMORY.md
cat "$MEM"/.last_tidy
```

- 逐一讀完每個 `.md` 筆記，記下 `name`、`type`、`modified`。
- 找出 `MEMORY.md` 有列、但檔案不存在的條目（反之亦然）。

## 2. 對照 repo 與 issue（唯讀）

| 判斷 | 對照什麼 |
|---|---|
| 已被 repo 文件涵蓋 | `CLAUDE.md`、`CONTEXT.md`、`docs/context/`、`docs/adr/`、`docs/issue_rules.md` |
| 已被 issue 涵蓋 | `gh issue list --state all --limit 100 --json number,title,state` |
| 過時 | 提到的檔案、函數、規則已不存在或已改掉 |
| 重複 | 兩則筆記講同一件事 |

- 讀 issue 一律加 `--json`：純文字 `gh issue view` 經 rtk 會輸出空白。
- 判斷「已涵蓋」要附**出處**（檔名＋段落，或 issue 編號）。

## 3. 列出建議

| 建議 | 條件 |
|---|---|
| 刪除 | 過時，或內容已完整寫進 repo 文件／issue |
| 合併 | 重複或高度相關；附合併後的文字 |
| 保留 | 仍是未定案的想法或使用者偏好 |
| 移交 | 已成熟、該寫進 repo 文件；只建議，不代改 |

## 4. 回報並等確認

照 CLAUDE.md「回報法度」：

1. **第一句**：共幾則、建議刪幾則、合併幾則。
2. **表格**：條目、建議、理由、出處。
3. **需要你決定**：逐則請使用者回覆同意或修改。

**使用者確認前，不做第 5 步。**

## 5. 執行確認過的改動

- 只刪改使用者同意的條目。
- 合併時保留原筆記的 frontmatter 格式，`modified` 改成現在時間。
- 更新 `MEMORY.md` 索引：一則一行，與實際檔案一致。

## 6. 記錄整理日期

```bash
date +%F > "$MEM/.last_tidy"
```

- 就算這次沒有任何改動，也要寫入（代表已檢查過）。
- 使用者中途喊停、沒做完：**不寫**，下次 hook 會再提醒。

## 7. 結尾回報

- 實際刪了、合併了、保留了哪些（表格）。
- 有「移交」建議的，列出要寫進哪個文件，問使用者要不要另外處理。
