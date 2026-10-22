---
name: daily-run
description: 每晚交 D-Plan 與結算的作業程序：先 settle.py 結算今天，再 main.py 寫下一交易日的 D-Plan，讀每晚異常事件檔判斷能不能上傳。用法：/daily-run test [結算日]（主辦方測試帳戶）、/daily-run formal [結算日]（正式）、/daily-run formal --first-day。
argument-hint: "test|formal [YYYY-MM-DD] [--first-day]"
disable-model-invocation: true
---

# /daily-run：每晚結算＋寫 D-Plan

參數：`$ARGUMENTS`

這個 skill 會寫持倉檔與 D-Plan，只在使用者輸入 `/daily-run` 時執行。**不上傳 D-Plan**（人工上傳），**不處理 LLM 逾時**（#2 的範圍）。背景見 `docs/context/dplan_and_settlement.md` §1、§6，ADR-0006、0007、0011。

Python 一律用 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。

## 1. 判斷模式（先跟使用者講一句判斷結果再動手）

| 第一個參數 | 模式 | 指令帶 | 寫到哪 |
|---|---|---|---|
| `test` | 主辦方測試帳戶 | `--mode test` | `data/test`、`logs/test`、`reports/test` |
| `formal` | 正式比賽 | `--mode formal` | `data/`、`logs/`、`reports/` |
| 其他或空白 | — | — | **停下來問**是 `test` 還是 `formal`，不要自己猜 |

- 結算日 T：第二個參數；沒給就用今天。`--first-day` 只配 `formal`，先做第 7 節。
- 模式**只靠 `--mode`**：名單、開賽日、目錄都由它帶出（`config/run_mode.py`、ADR-0008）。不要另外加 `TEST_MODE`、`COMPETITION_START` 等環境變數。
- 資料包由使用者放進 `reports/{T}/`（兩種模式都放這裡；測試也可放 `reports/test/{T}/`）。`settle.py` 自己找，找不到會報錯（第 3 步）。
  - 動手前先列出 `reports/{T}/` 裡檔名含 `datapack` 的檔案、修改時間，請使用者確認。**修改時間不是今天要特別提醒**，可能還沒下載今晚的。

## 2. 前置檢查（唯讀，不改任何檔）

讀持倉檔的 `date`：測試讀 `data/test/current_portfolio.json`，正式讀 `data/current_portfolio.json`。

| 狀況 | 怎麼做 |
|---|---|
| 持倉日期＝T 的前一交易日 | 正常，往下做 |
| 持倉日期＝T（今晚已經結算過） | 跳過第 3 步，直接做第 4 步。D-Plan 已經存在時，先問要不要重寫 |
| 持倉日期更早 | 中間漏結算了。停下來，列出缺哪幾天，問使用者 |

兩種模式都要確認：資料包的 `trade_date` 是交易日（`utils.runtime.trading_calendar.is_trading_day`），而且 `as_of_date` 不是 null（null 代表結算還沒產生，第一個交易日除外）。

## 3. 結算 T

- 指令：`python3 settle.py --mode <test|formal> --date T`
- 第一行會印出用的是哪個資料包檔，回報給使用者。

exit 不是 0 時：讀事件檔裡的 `SETTLE_FAILED` 訊息，回報給使用者並停下來。找不到資料包時，訊息會列出要放的資料夾。**不要自己加 `--force-rollover` 重跑**，除非使用者同意。

## 4. 寫下一交易日的 D-Plan

- 下一交易日：從事件檔 `SETTLEMENT_SUMMARY` 的 `detail.next_trade_date` 讀；如果第 3 步跳過了，就用 `utils.runtime.trading_calendar.next_trading_day(T)` 算。
- 指令：`python3 main.py --mode <同上> --date <下一交易日>`，用 `run_in_background` 執行，等完成通知，平常大約 4～12 分鐘。
- 輸出第一行是 `模式：…｜選股名單：…｜開賽日：…`，回報時照抄，讓使用者核對。
- 不要一邊等一邊重複讀輸出檔。等待期間可以先回報第 3 步的結果。

## 5. 讀事件檔、判斷能不能上傳

讀事件檔（每行一筆 JSON）：
- 測試：`logs/test/events/<T>.jsonl`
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
| 選股名單有沒有換（有才列） | | `SELECTION_LIST_CHANGED` |
| 委託筆數、D-Plan 路徑 | | `DPLAN_WRITTEN` |
| LLM 撰寫通過段數 | | `NARRATION_SUMMARY` |
| 繳交進度、累積警告、Active Share 連續天數 | | `SUBMISSION_PROGRESS`、`WARNING_STRIKES`、`ACTIVE_SHARE_STREAK` |

2. **異常清單**：所有 `fatal`、`error`、`warn`，照嚴重度排序，每筆一行，格式是 `code：message`。如果 `detail` 有關鍵資訊（股票代號、失敗原因、驗證錯誤），附在後面。
3. **細節要另外查時**：`DPLAN_VALIDATION_FAILED` 的 `detail.errors` 就是完整錯誤。其他細節去 `logs/[test/]daily_log_<D-Plan日>.json` 和 `inference_narration_<D-Plan日>.json` 查，**只在使用者問或判定需要時才讀**。

## 6. 上傳提醒（每晚，兩種模式都適用）

- 上傳時段：交易日前一天 19:30 到當天 08:55，每天最多 25 次，同檔名重傳會覆蓋。
- 有 `DATAPACK_NOT_IMPORTED`：上傳前先到後台「庫存明細」核對賣出股數。
- 上傳之後的事由使用者自己做，skill 到這裡結束。

## 7. `--first-day`（10/26 晚上到 10/27 開盤前，只做一次，見 #4）

先逐項列給使用者確認，**每一項都要使用者說好才動手**：

1. 確認 `.env` 的 `TEAM_ID` 有設定（只顯示有或沒有，不要印出值）。
2. 跨日記憶要清空：`data/warning_log.json`、`data/memory_store.json`（記憶庫，ADR-0012）。先顯示內容，使用者同意後才刪除。
3. 休市日清單已經核對到 11/27，不要再改。
4. 第一份資料包的 `as_of_date` 是 null、全部現金，放進 `reports/2026-10-23/`（10/27 的前一交易日），用 `settle.py --mode formal --date 2026-10-23` 匯入，**不要手動重設持倉**。

確認完以後，照第 3 到 5 步做正式模式。
