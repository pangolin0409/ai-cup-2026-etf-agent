---
name: issue
description: Session 開工與收工程序。/issue start [編號]：列出 open issue、選定一張、讀內文與留言、檢查標籤前置要求。/issue wrap：整理本次進度與證據、檢查 commit 編號、留言草稿經使用者確認才貼到 issue。
argument-hint: "start [編號] | wrap"
disable-model-invocation: true
---

# /issue：session 開工與收工

參數：`$ARGUMENTS`

**一個 session 處理一張 issue：開工用 `start` 選定，收工用 `wrap` 留言進度。**

規則本身見 `docs/issue_rules.md`，這裡只是執行步驟。背景見 #22。

- **不關閉 issue**：關閉一律由使用者確認。
- **不另開新 issue**：剩下的工作寫在原 issue 留言。
- 讀 issue 一律加 `--json`：純文字的 `gh issue view` 經 rtk 會輸出空白。

## 1. 解析參數

| 參數 | 做什麼 |
|---|---|
| `start` | 列出 open issue，請使用者選一張 |
| `start N` | 直接開工第 N 張 |
| `wrap` | 收工，issue 編號用本 session 開工那張 |
| 空白或其他 | 停下來問使用者要 `start` 還是 `wrap` |

---

## start：開工

### 1. 列出 open issue（沒給編號時）

```bash
gh issue list --state open --limit 50 --json number,title,labels
```

- 依優先排序：`P0` → `P1` → `P2` → 沒標優先。
- 用表格列出：編號、標題、類型、優先、狀態標籤。
- 請使用者選一張；**不要自己挑**。

### 2. 讀 issue

```bash
gh issue view N --json number,title,body,labels,state,comments
```

- issue 已關閉：告知使用者，問要不要換一張。
- 留言要讀完：上次進度、剩餘工作通常寫在最後一則。

### 3. 檢查前置要求

| 條件 | 要做的事 |
|---|---|
| 有 `待決定` | 列出要決定的事；**拍板前不改程式** |
| 有 `需回測` 或 `策略` | 提醒上線前要跑 `/strategy-replay` |
| 今天 ≥ 10/27 且不是 `bug` | 提醒開賽凍結規則（`docs/issue_rules.md` §6） |
| `git status` 有別張 issue 的改動 | 提醒使用者，先處理再開工 |

### 4. 回報

照 CLAUDE.md「回報法度」：

1. **第一句**：這張 issue 要做什麼、目前做到哪。
2. **完成條件**：逐條標 ✅ 已完成／⬜ 未完成。
3. **需要你決定**：`待決定` 的項目、或要選的做法。
4. 提出做法時附替代方案與優缺點，**使用者確認方向才動手**。

記住這張 issue 的編號，`wrap` 會用到。

---

## wrap：收工

### 1. 確認 issue 編號

- 用本 session `start` 的那張。
- 本 session 沒跑過 `start`：問使用者是哪一張。

### 2. 收集事實（唯讀）

```bash
git status --short
git log --oneline -15
gh issue view N --json title,body,labels,comments
```

| 檢查 | 有問題時 |
|---|---|
| 本 session 的 commit 沒附 `(#N)` | 列出來告知使用者；**不改寫已有的 commit** |
| 有未 commit 的改動 | 列出檔案，問要不要先 commit |
| `策略` 類卻沒跑過回放 | 在留言標註「尚未回放」 |

### 3. 寫留言草稿

結構照「回報法度」，GitHub 細節用 `<details>` 摺疊：

1. **重點**：本次做了什麼（≤3 項）。
2. **證據**：測試結果、真實資料重跑的數字、回放表格。沒有就寫「無」，**不要編**。
3. **完成條件**：逐條 ✅／⬜。
4. **剩餘工作／需要你決定**：下一個 session 從哪裡接手。
5. `<details>`：commit 清單、改動檔案、指令輸出。

草稿寫到 `$SCRATCH/issue_N_wrap.md`（`$SCRATCH` 是本 session 的 scratchpad）。

### 4. 給使用者確認後才貼

- 在對話顯示草稿重點，附檔案連結。
- 使用者同意後：

```bash
gh issue comment N --body-file "$SCRATCH/issue_N_wrap.md"
```

- 內文的完成條件 checkbox 要不要打勾，另外問使用者。

### 5. 結尾提醒

- 完成條件全部 ✅：問使用者**要不要關閉**；使用者說要才執行 `gh issue close N`。
- 還有 ⬜：說明下個 session 用 `/issue start N` 接手。
