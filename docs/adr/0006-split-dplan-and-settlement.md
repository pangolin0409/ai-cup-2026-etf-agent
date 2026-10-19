# ADR 0006: 寫 D-Plan（main.py）與結算（settle.py）拆成兩段，以計畫紀錄銜接

日期：2026-10-12　｜　證據：`0df8e68`；`main.py`、`settle.py`、`utils/portfolio_writer.py` 模組說明；`docs/architecture.md` §3；被取代的做法原記錄於 memory `portfolio_rollover_and_multiday_bugs.md`（已於 2026-10-15 刪除）

## Status (狀態)
Accepted。取代原本「main.py 跑完當場回寫持倉」的做法。

## Context (背景/脈絡)
正式時程是 T 日開盤前繳 D-Plan，主辦方以 T 日成交均價撮合。原本 `main.py` 一次跑完：寫 D-Plan 並馬上回寫持倉。但在 T 日開盤前執行時，還不知道 T 日均價，只能拿 T-1 收盤價當成交價，帳本每天都會偏離主辦方的結算，而且偏差會累積。

## Decision (決策/方案)
拆成兩支程式、兩個時間點：

- **`main.py`（T-1 晚上～T 開盤前）**：只寫 D-Plan，並存一份計畫紀錄 `plan_records/plan_{日期}.json`（盤前持倉＋實際繳交的委託）。執行前檢查持倉已結算到前一交易日，沒結算就拒跑。
- **`settle.py`（T 收盤後）**：依計畫紀錄裡**實際繳交的委託**，用 T 日成交均價結算、用收盤價算淨值；沒有成交價的視為未成交。重跑時從盤前持倉重算，不會重複疊加。

每天晚上的順序固定為「先 settle 今天，再 main 明天」。

## Consequences (後果/影響)
- 好處：帳本計算方式與主辦方規則一致；D-Plan 沒寫出來時（ADR-0005 驗證失敗）會被正確記成「沒有委託」，不會結算一筆根本沒交的單。
- 好處：結算可以安全重跑。
- 代價：每天多一個人工步驟，順序搞錯就會被擋下（需人記得先 settle）。
- 技術債（已清）：舊的當場結算路徑（`settle_immediately=True` → `roll_forward_portfolio()`）原本留給雙軌實驗（ADR-0004），已於 2026-10-19 刪除（#18）；`main.py` 現在只剩寫 D-Plan 一條路。
- 後續：10/13 再把結算的權威來源改為主辦方資料包（ADR-0007）。
