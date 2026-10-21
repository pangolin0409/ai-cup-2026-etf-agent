---
name: daily-run
description: 每晚交 D-Plan 與結算的作業程序：先 settle.py 結算今天，再 main.py 寫下一交易日的 D-Plan，讀每晚異常事件檔判斷能不能上傳。用法：/daily-run <結算日>（練習）、/daily-run（正式，抓 reports/{作業日}/ 裡最新的資料包）、/daily-run --datapack <檔案>、/daily-run --first-day。
argument-hint: "[YYYY-MM-DD | --datapack <檔案> | --first-day]"
disable-model-invocation: true
---

# /daily-run：每晚結算＋寫 D-Plan

參數：`$ARGUMENTS`

這個 skill 會寫持倉檔與 D-Plan，只在使用者輸入 `/daily-run` 時執行。**不上傳 D-Plan**（人工上傳），**不處理 LLM 逾時**（#2 的範圍）。背景見 `docs/context/dplan_and_settlement.md` §1、§6，ADR-0006、0007、0011。

Python 一律用 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。

## 1. 判斷模式（先跟使用者講一句判斷結果再動手）

| 參數 | 模式 | 環境變數 | 結算日 T |
|---|---|---|---|
| `YYYY-MM-DD` | 練習 | `TEST_MODE=true` | 參數本身 |
| 空白 | 正式 | `TEST_MODE=false` | 從資料包讀 |
| `--datapack <檔案>` | 正式 | `TEST_MODE=false` | 從資料包讀 |
| `--first-day` | 正式首日 | `TEST_MODE=false` | 先做第 6 節 |

- 每個指令都**明確帶上** `TEST_MODE=true` 或 `TEST_MODE=false`，不要依賴 `.env`。
- 正式模式、參數空白時：在 `reports/*/` 找檔名含 `datapack`（不分大小寫）、修改時間最新的 `.json`。
  - 慣例：一晚一個作業日資料夾 `reports/{T}/`（T＝今晚結算的交易日），資料包、寫給 T+1 的 D-Plan、報告書都放這裡（`utils/runtime/report_paths.py`）。
  - 資料包放錯資料夾（資料夾日期 ≠ 資料包 `as_of_date`）：提醒使用者，但照資料包結算。`as_of_date` 是結算日＝作業日；`trade_date` 是要交 D-Plan 的下一交易日（`utils/data/datapack.py settled_date_of`）。
  - 資料夾不存在或是空的：停下來問使用者檔案在哪裡。
  - 找到後：列出檔名、修改時間、`trade_date`、`as_of_date` 請使用者確認。**如果修改時間不是今天，要特別提醒**，可能還沒下載今晚的。

## 2. 前置檢查（唯讀，不改任何檔）

讀持倉檔的 `date`：練習讀 `data/test/current_portfolio.json`，正式讀 `data/current_portfolio.json`。

| 狀況 | 怎麼做 |
|---|---|
| 持倉日期＝T 的前一交易日 | 正常，往下做 |
| 持倉日期＝T（今晚已經結算過） | 跳過第 3 步，直接做第 4 步。D-Plan 已經存在時，先問要不要重寫 |
| 持倉日期更早 | 中間漏結算了。停下來，列出缺哪幾天，問使用者 |

正式模式另外確認：資料包的 `trade_date` 是交易日（`utils.runtime.trading_calendar.is_trading_day`），而且 `as_of_date` 不是 null（null 代表結算還沒產生，第一個交易日除外）。

## 3. 結算 T

- 練習：`TEST_MODE=true python3 settle.py --date T`
- 正式：`TEST_MODE=false python3 settle.py --datapack <檔案>`

exit 不是 0 時：讀事件檔裡的 `SETTLE_FAILED` 訊息，回報給使用者並停下來。**不要自己加 `--force-rollover` 重跑**，除非使用者同意。

## 4. 寫下一交易日的 D-Plan

- 下一交易日：從事件檔 `SETTLEMENT_SUMMARY` 的 `detail.next_trade_date` 讀；如果第 3 步跳過了，就用 `utils.runtime.trading_calendar.next_trading_day(T)` 算。
- 指令：`TEST_MODE=<同上> python3 main.py --date <下一交易日>`，用 `run_in_background` 執行，等完成通知，平常大約 4～12 分鐘。
- 不要一邊等一邊重複讀輸出檔。等待期間可以先回報第 3 步的結果。

## 5. 讀事件檔、判斷能不能上傳

讀事件檔（每行一筆 JSON）：
- 練習：`logs/test/events/<T>.jsonl`
- 正式：`logs/events/<T>.jsonl`

**只看每支程式最後一次執行的事件**：同一晚重跑會追加，所以從各程式最後一個 `RUN_START` 讀到它的 `RUN_END`。

**先檢查有沒有跑完**：settle.py 和 main.py 都要有 `RUN_END`，而且 `severity` 是 `info`。有 `RUN_START` 但沒有 `RUN_END`，代表程式中途掛了。

用下面的格式回報，**判定放第一行**：

```
判定：可以上傳 / 先處理再上傳 / 今晚沒有 D-Plan 可上傳
```

| 有沒有這個嚴重度 | 判定 |
|---|---|
| 有任何 `fatal`，或缺 `RUN_END` | 今晚沒有 D-Plan 可上傳 |
| 有任何 `error` | 先處理再上傳 |
| 只有 `warn`／`info` | 可以上傳（warn 要列出來給使用者看） |

接著回報：

1. **摘要表**：

| 項目 | 值 | 來源事件 |
|---|---|---|
| 結算後持股、現金比例、淨值 | | `SETTLEMENT_SUMMARY` |
| 官方累計違規／異常提示 | | `OFFICIAL_COMPLIANCE_TOTAL` |
| 最終判定、預估持股、委託後現金比例 | | `FINAL_DECISION` |
| 委託筆數、D-Plan 路徑 | | `DPLAN_WRITTEN` |
| LLM 撰寫通過段數 | | `NARRATION_SUMMARY` |
| 繳交進度、累積警告、Active Share 連續天數 | | `SUBMISSION_PROGRESS`、`WARNING_STRIKES`、`ACTIVE_SHARE_STREAK` |

2. **異常清單**：所有 `fatal`、`error`、`warn`，照嚴重度排序，每筆一行，格式是 `code：message`。如果 `detail` 有關鍵資訊（股票代號、失敗原因、驗證錯誤），附在後面。
3. **細節要另外查時**：`DPLAN_VALIDATION_FAILED` 的 `detail.errors` 就是完整錯誤。其他細節去 `logs/[test/]daily_log_<D-Plan日>.json` 和 `inference_narration_<D-Plan日>.json` 查，**只在使用者問或判定需要時才讀**。

## 6. 正式模式的提醒（每晚）

- 上傳時段：交易日前一天 19:30 到當天 08:55，每天最多 25 次，同檔名重傳會覆蓋。
- 有 `DATAPACK_NOT_IMPORTED`：上傳前先到後台「庫存明細」核對賣出股數。
- 上傳之後的事由使用者自己做，skill 到這裡結束。

## 7. `--first-day`（10/26 晚上到 10/27 開盤前，只做一次，見 #4）

先逐項列給使用者確認，**每一項都要使用者說好才動手**：

1. 確認 `.env` 沒有 `TEST_MODE=true`，`TEAM_ID` 有設定（只顯示有或沒有，不要印出值）。
2. 跨日記憶要清空：`data/warning_log.json`、`data/memory_store.json`（記憶庫，ADR-0012）。先顯示內容，使用者同意後才刪除。
3. 休市日清單已經核對到 11/27，不要再改。
4. 第一份資料包的 `as_of_date` 是 null、全部現金，用 `settle.py --datapack` 匯入，**不要手動重設持倉**。

確認完以後，照第 3 到 5 步做正式模式。
