# ADR 0011: 每晚作業的異常統一寫進一個事件檔，由程式寫、skill 讀

日期：2026-10-15　｜　證據：#21、#3；`utils/run_events.py`、`utils/logger.py` 的 `RunEventLog`、`main.py`、`settle.py`；`test/test_run_events.py`（EVNT-01～14）；`docs/context/dplan_and_settlement.md` §6

## Status (狀態)
Accepted。

## Context (背景/脈絡)
開賽後每個交易日晚上都要「先 settle 今天、再 main 明天」，然後判斷 D-Plan 能不能上傳。這個判斷要交給 `/daily-run` skill（#3），但異常的落點很分散：

- 有的只印在 stdout（結算作廢、對帳差異、官方違規）；有的只在 `daily_log`（D-Plan 驗證失敗細項，stdout 只寫「未產生」）；有的在 `inference_narration_*.json`、`current_portfolio.json` 的 `datapack` 欄位。
- 有的完全靜默：0050、SOX 抓不到時例外被吞掉，用中性值繼續跑。
- `daily_log` 在 main.py 結束時才一次寫出，中途失敗什麼都不留；settle.py 沒有日誌。

10/14 的 0050 缺資料、撰寫超時，都是事後才發現。

考慮過的做法：

- **A. skill 只是一份檢查清單**：由 Claude 自己讀 log 判斷。每次判斷不一致，靜默的異常抓不到。
- **B. skill 附一支檢查腳本**：判斷穩定，但多一支程式要維護，而且它得知道每個檔案的格式。使用者不採用。
- **A+. skill 照表讀各個檔案的固定欄位**：不寫新程式，但 skill 綁死在五六個檔案的內部格式上，中途失敗和靜默的異常照樣看不到。

## Decision (決策/方案)
由產生異常的程式自己把異常寫進同一個檔，skill 只讀這個檔：

- **位置**：`logs/events/{作業日}.jsonl`（練習模式在 `logs/test/events/`，沿用 ADR-0008 的目錄切換）。作業日＝當晚結算的交易日 T：settle.py 結算 T、main.py 寫 T+1 的 D-Plan，兩者寫進同一個檔。
- **當下追加（JSONL）**：每個事件發生就寫一行，不等程式結束。兩支程式都記 `RUN_START`／`RUN_END`，**有 START 沒有 END 就代表中途掛了**。
- **固定欄位**：`timestamp`、`program`、`stage`（settle／premarket／pipeline／dplan／tracker）、`severity`、`code`、`message`、`detail`。
- **四級嚴重度**：
  - `info`：正常的摘要
  - `warn`：上傳前看一眼
  - `error`：上傳前一定要處理或確認
  - `fatal`：今晚沒有 D-Plan 可以上傳
- **只在主流程的關口寫，不改各 Agent**：`main()`、`run_pipeline()`（LangGraph 跑完後、D-Plan 驗證後）、settle.py 結算後各寫一次。由 `utils/run_events.py` 的純函數把 `final_state`、結算結果翻成事件；靜默的異常從結果裡的旗標判斷（例：`index_data_available=False`）。
- **原有日誌不動**：`daily_log`、`inference_narration` 照舊，事件檔只放要人注意的事，`detail` 指向細節所在。

## Consequences (後果/影響)
- 好處：skill 只讀一個檔，不用知道其他檔案的格式。中途失敗、0050／SOX 缺資料、D-Plan 驗證細項、結算後現金達上限，現在都有紀錄。判斷邏輯是純函數，可以寫測試。
- 好處：10/15 練習實跑時，事件檔抓到 2892 因漲價超過 10% 進入寬限期，這件事 stdout 沒有提示。
- 代價：新增一種異常時，要記得在 `run_events.py` 補事件，不然 skill 看不到。事件格式（code、severity）成為 skill 依賴的介面，改格式要連 skill 一起改。
- 已知限制：
  - 官方 `compliance.incidents` 是累計清單，事件只列結算日當天新增的。
  - LLM 逾時沒有獨立事件，只出現在 `NARRATION_FALLBACK` 的失敗原因裡（#2）。
  - 第二階段約 15 項異常還沒接，例如持股資料新鮮度、Layer3 名單新鮮度、`outcome=unknown` 的處理。
