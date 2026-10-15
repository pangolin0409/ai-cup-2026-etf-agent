# ADR 0001: 多 Agent LangGraph 流程，數字由程式規則決定、LLM 只做判斷與敘述

日期：2026-09-26（以 first commit 為準；實際決定更早，約 9 月中）　｜　證據：`58a4427`；`orchestrator.py`、`agents/allocator.py`、`agents/meta_agent.py`、`agents/strategist.py` 模組說明；`config/settings.py`（`ENABLE_LLM_NARRATIVE`）；`my_doc/dev_requirement.txt` §2

> 證據說明：這個決定早於 git 歷史（9/26 才有第一個 commit），沒有獨立 commit 可引用，以上列程式模組說明與最初需求文件為證據。

## Status (狀態)
Accepted（仍是系統主幹）

## Context (背景/脈絡)
每天要自動產出一份合規、可重現、能被驗證的投資決策。LLM 算數字不可靠，輸出格式也可能出錯；而比賽有硬規則（現金上限、單股上限、Active Share 等），算錯一次就可能被警告。同時需要「解釋為什麼」的文字，這是 LLM 擅長的部分。

## Decision (決策/方案)
採用 LangGraph 串接固定節點：載入行情 → Selector → Strategist → Allocator → Risk Checker → Compliance Checker → Meta Agent。

- **反饋迴圈**：Risk 與 Compliance 不通過時各自最多退回 Allocator 2 次；Compliance 嚴重失敗可重新選股 1 次；Meta 做最終決策、不再調整。
- **分工**：所有數字與安全開關由程式決定。Allocator、Risk、Compliance 100% 確定性、不呼叫 LLM；Meta 的決策表（含「嚴重失敗→全部轉現金」）也是程式。LLM 只做兩件事：Strategist 在非硬停損的股票上做買／賣／觀望判斷；Meta 寫四段報告敘述。
- **保底**：LLM 不可用或輸出沒過驗證時，一律退回規則版本或模板文字，整條流程沒有網路也能跑完並產生正確數字。

## Consequences (後果/影響)
- 好處：數字可重現、可單元測試（測試全部離線執行，10/15 共 369 筆通過）；LLM 出錯不會讓錯誤數字進到委託。
- 代價：Allocator 調整後一律先回 Risk 再到 Compliance，因合規退回也會用掉風險重試次數（orchestrator 模組說明自承，評估後不修）。
- 已知限制：ADR-0002 之後，「重新選股」只會拿到同一份週名單，實質無效（selector 模組說明，接受不修）。
- 延伸：LLM 的角色後來在 Layer3 選股（ADR-0002）與 D-Plan 文字（ADR-0010）擴大，但「程式定數字、LLM 不得推翻」的原則不變。
