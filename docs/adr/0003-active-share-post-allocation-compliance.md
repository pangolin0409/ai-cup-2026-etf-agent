# ADR 0003: Active Share 改由配置後的 Compliance 精確驗證與精確反饋

日期：2026-09-25　｜　證據：`agents/selector.py` 模組說明【2026-09-25 拔掉 Active Share 預防性排除】；`config/settings.py`（`ACTIVE_SHARE_TRIM_RATIO`、`ACTIVE_SHARE_ADJUSTMENT_MAX_STOCKS`）；`agents/compliance_checker.py` `check_active_share()`；`agents/allocator.py` `apply_active_share_feedback()`；被取代的設計原記錄於 memory `active_share_crowdedness_design.md`（9/20；已於 2026-10-15 刪除）；後續 `f89844f`、`93fb122`

> 證據說明：決定早於 git 歷史，以模組說明與設定檔註解為證據。

## Status (狀態)
Accepted。取代 2026-09-20 的「選股階段擁擠度排除＋Compliance 驗證」兩層設計。

## Context (背景/脈絡)
比賽要求我們的投組與主動式 ETF 持股不能太像（Active Share 不能低於門檻）。原設計在選股階段就把跟主動 ETF 重疊過高的股票（例如 2330、2454 這類共識股）整檔排除。問題是選股階段還沒有權重，只能用粗略的「是／否」判斷，不管基本面訊號多強都得犧牲掉。

## Decision (決策/方案)
- 選股階段不再排除任何股票；重疊程度（擁擠度）只當 D-Plan 的旁證資料。
- 配完權重後，由 Compliance 用官方公式計算 Active Share。
- 不通過時，Allocator 找出投組前幾大裡與最差那檔 ETF 重疊最深的持股，把權重砍半（不是砍到 0），一次最多調整 5 檔，再重新檢查（沿用 ADR-0001 的反饋迴圈）。

## Consequences (後果/影響)
- 好處：判斷放在有權重資訊的地方，結果更準。模組說明記載以真實資料驗證，1 輪調整就把 Active Share 從 29.1% 拉到 49.7%。
- 好處：規則變更容易吸收。2026-10-07 主辦方簡訊公告改為「前 15 大、低於 15% 才違規」，只需改常數並改為自動抓 ETF 完整持股（`f89844f`、`93fb122`）。
- 代價：違規要等配完權重才發現，靠反饋迴圈修正；若反饋次數用完仍不過，依 ADR-0001 的上限規則交給 Meta 決策（可能帶合規警告放行），不保證一定合規。
