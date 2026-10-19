# ADR 0004: 有／無 Layer3 的雙軌前瞻實驗

日期：2026-09-29（建立）／2026-10-12（退役）　｜　證據：`49938a2`（10/07 commit 基礎設施）、`4b50f79`、`7d17e5d`（10/13 commit 退役）；`config/settings.py` 的退役註解；`stock_selection/build_layer3_as_of.py` 模組說明（`run_shadow_b.py`、`SHADOW_B_MODE` 已於 #18 刪除）；`docs/context/stock_selection.md`

## Status (狀態)
Deprecated（已退役，`7d17e5d`）

## Context (背景/脈絡)
ADR-0002 讓 Layer3 由 LLM 讀「現在」的總經報告與法說會做判斷，無法用歷史資料回測。我們需要知道 Layer3 到底有沒有比「只用 Layer2 分數」更好，否則等於多付 LLM 成本卻不知道有沒有用。

## Decision (決策/方案)
- 把 Selector 與 Allocator 改成可注入資料來源（`build_orchestrator(selector_agent)` 等），兩組共用 100% 相同的流程，只換選股輸入：A 組有 Layer3，B 組只用 Layer2 排序。
- 以 9/21 作為重建基準日（當天 Layer3 的輸入本來就合法、不會用到未來資訊），兩組資料分目錄存放，用真實市場資料每天前瞻執行。
- 2026-10-12 退役：A 組 9/21–10/8 的資料轉為練習帳本，B 組沒有資料直接移除，移除 `run_dual_track.py`。

## Consequences (後果/影響)
- 留下的資產：可注入資料來源的介面，以及 A 組帳本成為練習帳本（ADR-0008 的練習模式沿用 9/21 名單即由此而來）。
- 結論：使用者 2026-10-15 確認「Layer3 有加分」，因此保留 Layer3。但**當時沒有留下量化紀錄**（沒有兩組報酬或勝率對照數字可查），這個結論日後無法重現驗證。
- 技術債（已清）：`run_shadow_b.py`、`SHADOW_B_MODE` 開關與 `main.run_pipeline` 的注入參數已於 2026-10-19 刪除（#18）。Selector 的 Layer2-only 載入函式仍保留。
