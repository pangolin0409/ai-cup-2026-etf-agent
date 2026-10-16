---
name: strategy-replay
description: 策略回放：改了買賣規則或配置之後，用新規則把練習期過去 N 天重跑一次，比對改前（main）與改後（工作目錄）的交易筆數、來回交易、交易成本、合規、淨值。用法：/strategy-replay（全部天數）、/strategy-replay 10（最近 10 天）。
argument-hint: "[N 天]"
disable-model-invocation: true
---

# /strategy-replay：策略改動的回放驗證

參數：`$ARGUMENTS`

**回放＝改了規則之後，用新規則把過去 N 天重跑一次，比對改前改後的買賣。**

只在使用者輸入 `/strategy-replay` 時執行。全程**不改正式檔、不 commit、不貼 issue**；結果顯示在對話，要不要貼到 issue 由使用者決定。背景見 #19。

Python 一律用 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。下面用 `$PY` 代表這個路徑、`$SCRATCH` 代表本 session 的 scratchpad 目錄。

## 何時使用

| 情況 | 用不用 |
|---|---|
| 改買賣規則（停損、超買、冷卻期，`agents/strategist.py`） | ✅ |
| 改配置或上限（單股、產業、資金再分配，`agents/allocator.py`、`config/settings.py`） | ✅ |
| 修 bug、改 D-Plan 文字、改測試 | ❌ |
| 改選股 Layer1–3 | ❌（Layer3 無法回測，屬 #20） |

## 1. 解析參數

- 空白：全部可用天數。
- 正整數 N：最近 N 天。
- 其他：停下來問使用者。

## 2. 前置檢查（唯讀）

```bash
git diff main --stat
git status --short
```

- 跟 `main` 沒有任何差異：**停下來告知使用者，不跑**。
- 有新檔案（`??`）但沒有 `git add`：提醒使用者，新檔案的內容在工作目錄版本裡算得到，但 `git diff` 看不到。
- 先跟使用者講一句：這次比對的是哪些檔案的改動。

## 3. 跑回放

```bash
git worktree add --detach "$SCRATCH/replay_main" main
$PY strategy_replay.py run --code-root "$SCRATCH/replay_main" [--days N] --output "$SCRATCH/replay_before.json"
$PY strategy_replay.py run --code-root . [--days N] --output "$SCRATCH/replay_after.json"
$PY strategy_replay.py compare "$SCRATCH/replay_before.json" "$SCRATCH/replay_after.json"
git worktree remove --force "$SCRATCH/replay_main"
```

- 中途失敗也一定要執行最後一行，移除 worktree。
- `run` 印出 ⚠️（N 超過可用天數）時，轉告使用者。
- 每次約 10 秒，不呼叫 Gemini、不連網路。

## 4. 回報

照 CLAUDE.md「回報法度」：

1. **第一句就是結論**：改後交易變多還是變少、成本差多少、合規有沒有變差。
2. 貼 `compare` 印出的表格（含吻合率）。
3. 主動點出**跟預期不符**的地方。例如只想減少賣出，結果買進也變了。
4. 逐日差異放 `<details>` 或置底。
5. 最後問使用者：要不要 commit 上線、要不要把表格貼到對應的 issue。

結論一定要附這句：**回放只確認行為與副作用，天數少、單一盤勢，淨值差異不足以證明績效變好。**

## 回放規則（由 `strategy_replay.py` 強制執行，不要繞過）

| 規則 | Why |
|---|---|
| 指標讀 `logs/test/daily_log_*.json` 當天實際值，不重抓 yfinance | 重算的數字可能跟正式執行時對不起來 |
| 起點讀 `data/test/portfolio_history/` 中第一個回放日前一天的真實持股 | 空手起點測不到停損、超買、趨勢反轉等賣出訊號 |
| T 日決策只用 T 日日誌，成交價才用 T 收盤後的資料 | 避免偷看未來 |
| 直接跑正式的 LangGraph 流程與 `settle_positions()`，只換掉市場資料來源與 LLM | 不照抄常數，正式程式一改就自動跟上 |
| Strategist／Meta 一律走規則版，不呼叫 Gemini | 結果固定、可重現 |
| 資料一律讀工作目錄那份，改前改後相同 | 差異只來自程式 |
| 固定 `PYTHONHASHSEED=0`（腳本自動處理） | 正式流程有些決策受 set 順序影響，不固定就會混進隨機差異 |

## 已知限制（回報時視情況提醒）

- **規則版 ≠ 正式行為**：正式流程每天都用 LLM 決定買賣。規則版改前與實際交易的吻合率約 27%（2026-10-16 量測）。所以回放測的是「規則改動本身」的效果。
- **成交價**：10/08 以前用當天成交均價；10/12 起日誌只有前日收盤價，改用 T 收盤價代替均價。
- **沒有歷史的狀態**：主動型 ETF 持股用現在的檔案；單股超限寬限期從空白開始。
- **選股名單**：一律用練習名單（9/21 版）。9/21–10/08 實際用的是 Layer2 名單。
- **可回放天數**：目前 16 天（9/22–10/16）。每多一天練習或正式日誌，就多一天可回放。
