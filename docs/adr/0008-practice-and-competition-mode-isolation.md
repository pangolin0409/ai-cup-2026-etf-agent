# ADR 0008: 練習模式與正式模式隔離

日期：2026-10-13（強化完成；`TEST_MODE` 本身早於 9/26 first commit）　｜　證據：`58a4427`、`d5229f3`、`7d17e5d`；`config/settings.py`（`TEST_MODE`、`PRACTICE_SELECTION_AS_OF` 及其註解）；`utils/submission_tracker.py` 模組說明

## Status (狀態)
Accepted

## Context (背景/脈絡)
開賽（10/27）前要每天練習完整流程，但練習會寫入持倉、日誌、報告與跨日追蹤狀態。若練習資料混進正式資料，會污染正賽的計數：累積警告、Active Share 連續天數、單股超限寬限期、繳交天數（24 個交易日至少交 22 天）。另外，練習帳本（原雙軌 A 組）是照 9/21 名單買的，跟正式 Layer3 名單只重疊一半；直接換正式名單，第一天就要出清十幾檔、超過 D-Plan 的委託上限。

## Decision (決策/方案)
- **模式寫在指令上**（2026-10-22，#33）：`main.py`、`settle.py` 必填 `--mode test／formal`，在 import settings 前設好 `TEST_MODE`（`config/run_mode.py`），`.env` 蓋不過；開賽日也只看模式（測試 10/21、正式 10/27），不讀環境變數。
- **整組目錄切換**：`TEST_MODE=true` 時，持倉、日誌、報告、資料包等「會被寫入」的路徑整組換到 `data/test`、`logs/test`、`reports/test`；唯讀參考資料（候選池等）不跟著換。練習與正式跑的是同一套 `settle.py` → `main.py`。
- **跨日追蹤器只看開賽後**：警告、Active Share 連續天數、寬限期讀檔時忽略 `COMPETITION_START` 以前的紀錄（`d5229f3`）。
- **繳交統計只看真實目錄**：`submission_tracker` 故意不跟著切換，練習或實驗產出不會被誤算成官方繳交。
- ~~練習固定用 9/21 名單~~（2026-10-22 廢止，#33）：`PRACTICE_SELECTION_AS_OF` 已刪除。測試帳戶跟正式共用同一份 Layer3 名單；名單跟昨天不同時 `main.py` 寫 `SELECTION_LIST_CHANGED` 警告。
- **只吃主辦方資料包**（2026-10-22，#33）：兩種模式都由使用者把資料包放進 `reports/{T}/`，`settle.py --date T` 去找，找不到就報錯；不再自己模擬資料包。
- 儀表板分練習／正式顯示，正式只顯示開賽日之後。

## Consequences (後果/影響)
- 好處：練習可以任意重跑任一天，不影響正式資料與正賽計數。
- 代價：沒有主辦方資料包就不能練習（自己模擬的路徑已刪）。
- 代價：路徑切換靠 `TEST_MODE`；`main.py`、`settle.py` 由 `--mode` 設好，其他入口（儀表板、回放）沒設就是正式；開賽前需依清單刪除追蹤檔（issue #4；原為 memory `competition_start_checklist.md`）。
- 技術債（已清）：同一機制原本還有 `SHADOW_B_MODE`（舊雙軌 B 組），已於 2026-10-19 刪除（#18）。

## 修訂紀錄
- 2026-10-22（#33）：10/22 測試單換手 27%、成本 158 萬。根因：測試帳戶要用正式名單、開賽日 10/21，兩個環境變數只寫在對話裡；隔晚 `/daily-run` 漏帶，退回 9/21 名單。改為 `--mode` 必填、開賽日依模式、刪 9/21 名單與自行模擬資料包。
