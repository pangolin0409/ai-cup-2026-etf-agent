# 架構決定紀錄（ADR）

ADR 只記錄**重要的架構改變**（系統結構、資料流、主要元件的新增或移除）；參數微調、策略規則、bug 修正不寫。
格式採 Michael Nygard 的結構：Status（狀態）／Context（背景）／Decision（決策）／Consequences（後果），每份不超過一頁 A4。
已 Accepted 的 ADR **不改寫內容**；決定改變時另寫一份新 ADR，並把舊的狀態改為「Superseded by ADR-XXXX」。

| 編號 | 標題 | 狀態 | 日期 | 一句話摘要 |
|---|---|---|---|---|
| [0001](0001-multi-agent-langgraph-rules-first.md) | 多 Agent LangGraph 流程，數字由程式規則決定 | Accepted | 2026-09-26 前 | Selector→Strategist→Allocator→Risk→Compliance→Meta 串成含反饋迴圈的流程，數字與安全開關由程式決定，LLM 只做判斷與敘述且有保底 |
| [0002](0002-weekly-layered-stock-selection.md) | 選股拆成每週 Layer1/2/3，每日 Selector 降為安全閥 | Accepted | 2026-09-24 | 「誰是好股票」改由每週三層選股決定，每日只套當日安全閥並遞補，配置權重改用 Layer2 分數 |
| [0003](0003-active-share-post-allocation-compliance.md) | Active Share 改由配置後 Compliance 驗證與反饋 | Accepted | 2026-09-25 | 不在選股階段整檔排除共識股，配完權重後依官方公式驗證，不過就把重疊最深的持股權重砍半 |
| [0004](0004-dual-track-forward-experiment.md) | 有／無 Layer3 的雙軌前瞻實驗 | Deprecated | 2026-09-29／10-12 退役 | 用可注入資料來源讓兩組共用同一流程對照 Layer3 價值；已退役，結論「有加分」但沒有量化紀錄 |
| [0005](0005-official-schema-dplan-gate.md) | 官方 D-Plan schema 作為寫檔前閘門 | Accepted | 2026-10-11／10-13 | 寫檔前先過官方 schema，再過語意檢查（含權重代入官方公式須還原同樣股數），不過就不寫檔 |
| [0006](0006-split-dplan-and-settlement.md) | 寫 D-Plan 與結算拆成兩段 | Accepted | 2026-10-12 | main.py 只寫 D-Plan 並留計畫紀錄，settle.py 收盤後依實際繳交的委託以當日均價結算 |
| [0007](0007-datapack-as-ledger-authority.md) | 主辦方資料包為帳本權威 | Accepted（倉位標籤部分由 0012 取代） | 2026-10-13 | 股數、現金、淨值、收盤價以資料包為準；練習模式產生模擬資料包，走同一個匯入流程 |
| [0008](0008-practice-and-competition-mode-isolation.md) | 練習模式與正式模式隔離 | Accepted | 2026-10-13 | 環境變數切換整組目錄、追蹤器忽略開賽前紀錄、繳交統計只看真實目錄、練習固定用 9/21 名單 |
| [0009](0009-exchange-data-as-price-authority.md) | 價格與交易日以交易日曆及交易所為權威 | Accepted | 2026-10-12～10-15 | 前一交易日由交易日曆決定，前日收盤價、均價、缺 K 棒以證交所／櫃買中心為準，查不到就報錯不充數 |
| [0010](0010-dplan-narration-blackboard.md) | D-Plan 文字改為事實黑板＋LLM 寫手＋雙層檢查 | Accepted（子決定 b 為 Proposed） | 2026-10-14 | 程式定事實與動作，LLM 依黑板撰寫，經規則檢查與 LLM 審查員把關，不過帶原因重寫、仍不過退回模板 |
| [0011](0011-nightly-run-event-log.md) | 每晚作業的異常統一寫進事件檔，程式寫、skill 讀 | Accepted | 2026-10-15 | settle.py 與 main.py 把要人注意的事當下追加到 `logs/events/{作業日}.jsonl`（RUN_START／END、四級嚴重度），/daily-run 只讀這個檔 |
| [0012](0012-unified-cross-day-memory-store.md) | 跨天記憶集中成單一記憶庫 | Accepted | 2026-10-18 | 6 處記憶搬進 `memory_store.json` 分個股／投組／市場三層，每欄位單一寫入者，main 存提案、settle 依成交落定 |
| [0013](0013-trade-limits-ledger.md) | 當天限制集中成一本限制帳 | Accepted | 2026-10-21 | 限制分 0–4 級寫進黑板 `trade_limits`、只增不改，Allocator 依區間一次分配，違反官方規則才照順序讓步 |
