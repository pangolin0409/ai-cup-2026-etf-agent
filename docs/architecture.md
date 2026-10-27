# 系統架構

> 依 2026-10-20 的程式碼整理（跨天記憶庫 #26、資料包結算、事件檔、雙軌程式碼刪除 #18 之後）。
> 架構有變動時請一併更新本檔。

系統分成兩個節奏不同的部分：

- **每週選股**（`stock_selection/`）：Layer1 → Layer2 → Layer3 決定「哪些股票值得持有」，大約一週跑一次，產出候選名單。
- **每日決策**分兩段，配合比賽時程：
  - `main.py`（T-1 晚上～T 開盤前）：用 T-1 收盤後的資料跑 `orchestrator.py`，寫出 D-Plan 與計畫紀錄，**不動持倉**。
  - `settle.py`（T 收盤後）：匯入使用者放進 `reports/T/` 的主辦方資料包（測試、正式都是），回寫持倉並落定跨天記憶。
  - 每天晚上的順序：先 `settle.py` 結算今天，再 `main.py` 寫明天。

---

## 1. 系統架構圖

```mermaid
flowchart TB
    subgraph EXT["外部資料源"]
        YF["yfinance<br/>個股 OHLC、0050、^SOX"]
        TWSE["TWSE<br/>上市收盤行情、成交均價、月營收"]
        TPEX["TPEx<br/>上櫃收盤行情、成交均價、月營收"]
        FM["Fundmeow<br/>主動型 ETF 持股"]
        DOCS["法說會文本<br/>玉山市場展望報告"]
        GEM["Google Gemini"]
        PACK["主辦方資料包<br/>（後台下載，正式模式）"]
    end

    subgraph WEEKLY["每週選股 stock_selection/（/weekly-selection，週五晚）"]
        L1["run_layer1.py<br/>基本面硬濾網"]
        L2["run_layer2.py<br/>動能／法人籌碼／營收加速度打分"]
        L3["run_layer3.py<br/>Stage1 總經旗標 + Stage2 跨股排序<br/>裁切到 20–30 檔、白話總結"]
        L1 --> L2 --> L3
    end

    subgraph DAILY["寫 D-Plan main.py（T 開盤前）"]
        PRE["前置作業<br/>交易日檢查、持倉已結算到 T-1、<br/>更新 ETF 持股、讀記憶庫、SOX risk-off"]
        GRAPH["LangGraph Orchestrator<br/>（見第 2 節）<br/>委託股數用交易所 T-1 收盤價"]
        POST["後置作業<br/>D-Plan 產生與驗證、計畫紀錄＋記憶提案、<br/>跨日合規追蹤"]
        PRE --> GRAPH --> POST
    end

    subgraph SETTLE["結算 settle.py（T 收盤後）"]
        STL["正式：匯入主辦方資料包<br/>練習：T 日均價模擬成交 → 包成資料包<br/>兩者都走 import_datapack()"]
    end

    subgraph STORE["本地狀態檔"]
        SEL[("stock_selection/output/<br/>layer2_candidates.csv<br/>layer3_final_selection.json<br/>layer3_plain_summary.json")]
        PORT[("data/current_portfolio.json<br/>data/portfolio_history/")]
        MEM[("跨天記憶庫（ADR-0012）<br/>data/memory_store.json<br/>data/memory_history/<br/>倉位標籤、冷卻期、超限寬限期、<br/>risk-off、Active Share 連續天數")]
        PLAN[("data/plan_records/<br/>plan_&lt;date&gt;.json<br/>（盤前持倉、委託、記憶提案）")]
        WARN[("data/warning_log.json<br/>警告紀錄")]
        DPK[("reports/作業日/<br/>匯入過的資料包（與 D-Plan、報告書同資料夾）")]
        ETF[("data/active_etf_holdings.json")]
    end

    subgraph OUT["產出 reports/、logs/"]
        DPLAN["D-Plan_&lt;team&gt;_&lt;date&gt;.json<br/>（官方 schema v4.3 驗證）"]
        RPT["decision_report_&lt;date&gt;.txt"]
        LOG["每日執行日誌、推論撰寫紀錄"]
        EVT["每晚異常事件檔<br/>logs/events/&lt;作業日&gt;.jsonl<br/>（ADR-0011）"]
    end

    TWSE & TPEX & YF --> L1
    TWSE & TPEX & YF --> L2
    DOCS --> L3
    GEM --> L3
    L2 --> SEL
    L3 --> SEL

    FM --> ETF
    SEL --> GRAPH
    PORT --> PRE
    MEM --> PRE
    ETF --> GRAPH
    YF --> GRAPH
    TWSE & TPEX --> GRAPH
    GEM --> GRAPH
    WARN <--> POST

    POST --> DPLAN & RPT & LOG
    POST --> PLAN
    PLAN --> STL
    PACK --> STL
    TWSE & TPEX --> STL
    STL --> PORT
    STL -->|"記憶提案＋實際成交<br/>落定"| MEM
    STL --> DPK
    PRE & POST & STL --> EVT
    EVT --> SKILL["/daily-run skill<br/>判斷能不能上傳"]

    SUBMIT["人工繳交<br/>（先到後台庫存明細核對賣出股數）"]
    DPLAN --> SUBMIT
```

重點：`main.py` 只**提案**跨天記憶（存進計畫紀錄），`settle.py` 依實際成交才**落定**到記憶庫，
所以沒成交的委託不會留下「已賣出」「已加碼」之類的記憶（ADR-0012）。

---

## 2. LangGraph 節點與反饋迴圈

`orchestrator.py` 的 `build_orchestrator()` 組出來的圖。只有 Strategist 與 Meta Agent 會呼叫 LLM，其他節點都是確定性規則。

```mermaid
flowchart TD
    START((START)) --> LMD["load_market_data<br/>候選池 + 持股的技術指標、大盤狀態"]
    LMD --> OTL["open_trade_limits<br/>限制帳開工：單股上限、單日變動、冷卻期（ADR-0013）"]
    OTL --> SEL["Selector<br/>讀 Layer3 名單，套當日安全閥<br/>（超買、近 3 日重挫），不足就遞補"]
    SEL --> STR["Strategist 🤖<br/>BUY / HOLD / SELL 訊號<br/>硬停損由程式直接下，不經 LLM"]
    STR --> ALC["Allocator<br/>讀限制帳，區間內依偏好求解、讓步；整張股數、手續費／證交稅"]
    ALC --> RSK["Risk Checker<br/>5 個風險維度評分"]

    RSK -- "FEEDBACK_TO_ALLOCATOR<br/>（最多 2 次）" --> ALC
    RSK -- PROCEED_TO_COMPLIANCE --> CMP["Compliance Checker<br/>7 項競賽規則（含 Active Share、單股超限寬限期）"]

    CMP -- "FAIL_WITH_FEEDBACK<br/>（最多 2 次）" --> ALC
    CMP -- "CRITICAL_FAILURE<br/>且尚未重選過" --> RES["prepare_reselection<br/>重置 Risk／Compliance 重試預算"]
    RES --> SEL
    CMP -- "PASS / FAIL_BUT_PROCEED /<br/>已重選過的 CRITICAL_FAILURE" --> META["Meta Agent 🤖<br/>最終決策（程式判斷）+ 報告書敘述（LLM）<br/>關鍵缺陷時 FALLBACK_TO_CASH"]
    META --> END((END))
```

🤖 = 會呼叫 Gemini；LLM 不可用或輸出沒過驗證時，退回純規則版本。

---

## 3. 每日執行循序圖

### 3.1 寫 D-Plan：`main.py --mode <test|formal> --date T`（T-1 晚上～T 開盤前）

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant M as main.py
    participant ETF as update_active_etf_holdings
    participant MR as macro_risk_signals
    participant G as Orchestrator（LangGraph）
    participant A as Agents
    participant D as dplan
    participant S as settlement
    participant T as 跨日追蹤

    U->>M: python main.py --mode <test|formal> --date T
    Note over M: 事件檔（T-1 的 jsonl）記 RUN_START；之後各步驟的異常當下追加
    M->>M: 週末／休市日檢查（不是交易日就結束）
    M->>ETF: 從 Fundmeow 更新主動型 ETF 持股
    Note right of ETF: 失敗只印警告，沿用舊資料
    M->>M: 讀 current_portfolio、候選池、記憶庫 memory_store（倉位標籤補回持股，ADR-0012）
    M->>S: 持倉是否剛好結算到 T-1（空倉放行）
    Note right of S: 沒結算到 T-1 就拒絕執行，提示先跑 settle.py
    M->>MR: 用 ^SOX 判斷半導體 risk-off
    MR-->>M: active / 累積報酬

    M->>G: stream(initial_state)
    G->>A: load_market_data（yfinance 算指標；前日收盤價改用 TWSE／TPEx 官方數字）
    G->>A: Selector → Strategist → Allocator
    loop Risk／Compliance 反饋（各最多 2 次）
        G->>A: Risk Checker
        alt 風險過高
            A-->>G: FEEDBACK_TO_ALLOCATOR → Allocator 重算
        else 通過
            G->>A: Compliance Checker
            alt FAIL_WITH_FEEDBACK
                A-->>G: 回 Allocator 調整
            else CRITICAL_FAILURE（第一次）
                A-->>G: prepare_reselection → 回 Selector
            end
        end
    end
    G->>A: Meta Agent（最終決策 + 報告書）
    G-->>M: final_state（每個節點的更新都寫進日誌）
    M->>M: 事件檔：final_state 翻成事件（0050／SOX 缺資料、合規、最終判定…）

    M->>M: 寫 decision_report_{date}.txt
    M->>D: build_dplan(final_state)
    M->>D: validate_dplan（官方 schema → 引用鏈、覆蓋、超賣、硬規則）
    alt 驗證通過
        D-->>M: 寫 reports/{作業日}/D-Plan_{team}_{date}.json
    else 驗證失敗
        D-->>M: DPlanValidationError（只記錄，不寫檔）
    end
    M->>M: 事件檔：LLM 撰寫結果、D-Plan 寫出或驗證失敗細項
    M->>S: 存計畫紀錄 plan_{date}.json（盤前持倉、繳交的委託、記憶提案；沒寫出 D-Plan＝無委託）
    M->>M: 儲存日誌（記憶庫不在這裡寫，由 settle.py 依成交落定）
    M->>T: 繳交進度、警告累計、Active Share 連續天數（取自記憶提案）
    T-->>M: 摘要（附加到報告書第 9 節）
    M->>M: 事件檔：跨日追蹤、RUN_END（中途失敗則只有 PIPELINE_FAILED，END 為 fatal）
    M-->>U: 印出路徑、提醒到後台核對庫存、提醒收盤後結算
```

### 3.2 結算：`settle.py --mode <test|formal> --date T`（T 收盤後）

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant ST as settle.py
    participant S as settlement
    participant X as TWSE／TPEx
    participant PW as portfolio_writer

    Note over U,ST: 使用者把主辦方資料包放進 reports/T/；找不到就報錯，不自己模擬
    U->>ST: python settle.py --mode <test|formal> --date T
    ST->>S: 讀計畫紀錄 plan_{date}.json
    ST->>ST: 持倉檔日期是否等於寫 D-Plan 當下（或 T＝重跑）
    ST->>S: fetch_settlement_prices
    S->>X: T 日收盤行情、成交均價（含盤後定價）
    alt T 日資料還沒公布
        X-->>S: 查無 T 日資料
        S-->>U: 拒絕結算，稍後再跑
    else 已公布
        X-->>S: 均價、收盤價
        ST->>PW: settle_positions（照繳交的委託；無均價＝未成交）
        PW-->>ST: 新持倉、現金（依成交扣手續費／證交稅）、淨值（T 收盤價）
        ST->>PW: 寫 current_portfolio.json + portfolio_history/（不含倉位標籤）
        ST->>ST: 記憶提案＋實際成交 → 落定 memory_store.json + memory_history/
        ST->>ST: 事件檔（T 的 jsonl）：作廢、對帳差異、官方違規、結算後現金比例
        ST-->>U: 未成交清單、現金比例、淨值
    end
```

結算一律從計畫紀錄裡的盤前持倉算起，所以 `--force-rollover` 重跑同一天不會把交易疊加兩次。
正式模式匯入主辦方資料包時，股數、現金、可交易淨值以資料包為準，上圖的自行模擬只用來補成本價等輔助欄位並對帳；
練習模式把模擬結果照規格包成資料包，兩種模式最後都走同一個 `import_datapack()`。
D-Plan 驗證失敗時仍會留下計畫紀錄（委託為空），結算後持股不變，跟主辦方「沒收到委託」的結果一致。

---

## 4. 元件對照

| 元件 | 檔案 | 用 LLM？ | 職責 |
|---|---|---|---|
| Layer1 | `stock_selection/layer1_filter.py` | 否 | 基本面硬濾網（150 檔官方名單） |
| Layer2 | `stock_selection/layer2_filter.py` | 否 | 多因子打分，輸出 `layer2_candidates.csv` |
| Layer3 | `stock_selection/layer3_stage1.py`、`layer3_stage2.py` | 是 | 總經旗標、法說會判斷、跨股排序 |
| Selector | `agents/selector.py` | 否 | 當日安全閥 + 遞補 |
| Strategist | `agents/strategist.py` | 是（硬停損除外） | 布林 %B、死叉、倉位標籤狀態機 |
| Allocator | `agents/allocator/` | 否 | 讀限制帳（`utils/rules/trade_limits.py`）求解與讓步 → 整張股數、交易成本 |
| 結算 | `settle.py`、`utils/settle/settlement.py`、`utils/settle/portfolio_writer.py` | 否 | 照繳交的委託以 T 日均價成交，回寫持倉 |
| Risk Checker | `agents/risk_checker.py` | 否 | 5 個風險維度 |
| Compliance Checker | `agents/compliance_checker.py` | 否 | 7 項競賽規則 |
| Meta Agent | `agents/meta_agent.py` | 敘述文字才用 | 最終決策、報告書 |
| D-Plan writer | `utils/dplan/`（evidence、reasoning、orders、validation、builder） | 否 | 組出引用鏈，以官方 schema 驗證 |
| 跨天記憶庫 | `utils/settle/memory_store.py` | 否 | 個股／投組／市場三層記憶；main 存提案、settle 依成交落定（ADR-0012） |
| 異常事件檔 | `utils/runtime/run_events.py`、`utils/runtime/logger.py`（`RunEventLog`） | 否 | 把結算、決策流程、D-Plan、跨日追蹤的結果翻成事件，寫進每晚的 jsonl（ADR-0011） |

### 練習與實驗（不走正式繳交）

- **測試**：`--mode test` 跑同一套 `settle.py` → `main.py`，對象是主辦方測試帳戶（10/21 起），資料在 `data/test`，儀表板「練習」模式查看（ADR-0008）。開賽前的練習資料（9/21–10/23，10/21 帳本重設過）封存在 `data/`、`logs/`、`reports/` 的 `test_archive_1023`，回放用 `--data-set test_archive_1023`。
- 雙軌實驗（`run_dual_track.py` 乾淨雙軌、`run_shadow_b.py` B 組只用 Layer2 排序）已於 2026-10-12 退役（ADR-0004），不再每天執行。相關腳本、`SHADOW_B_MODE` 與當場結算路徑已於 2026-10-19 刪除（#18）。

---

## 5. D-Plan 的組成：每段內容從哪裡產生、又被誰讀取

> 依 2026-10-14 的程式碼整理。由上往下讀：原始資料 → 處理的組件 → 寫進 D-Plan 的哪一段 → 誰會讀它。

```mermaid
flowchart TB
    subgraph SRC["① 原始資料"]
        direction LR
        subgraph WEEKLY_SRC["每週（選股用）"]
            ESUN["玉山 2026Q4 展望報告"]
            FUGLE["富果法說會文字稿<br/>fetch_earnings_calls.py"]
        end
        subgraph DAILY_SRC["每天（交易用）"]
            YF["yfinance<br/>個股 K 線、0050"]
            EXCH["TWSE／TPEx<br/>前日收盤價"]
            SOXDATA["yfinance<br/>^SOX 費半指數"]
            ETFDATA["Fundmeow<br/>主動型 ETF 持股"]
            L2CSV["Layer2 多因子評分<br/>layer2_candidates.csv"]
        end
    end

    subgraph PROC["② 處理的組件"]
        L3["Layer1 → Layer2 → Layer3<br/>每週選股（Layer3 用 LLM 判斷）"]
        PLAIN["layer3_plain_summary<br/>白話改寫（LLM＋防編造檢查）→ 存檔"]
        MD["market_data<br/>技術指標、前日收盤價"]
        MACRO["macro_risk_signals<br/>半導體防禦模式"]
        subgraph GRAPH["LangGraph 每日流程"]
            direction LR
            SEL["Selector<br/>選股名單"] --> STR["Strategist<br/>買賣訊號＋理由（LLM）"]
            STR --> ALC["Allocator<br/>股數＋調整原因紀錄"]
            ALC --> RISK["Risk Checker"] --> COMP["Compliance Checker"]
        end
    end

    ESUN --> L3
    FUGLE --> L3
    L3 --> PLAIN
    L3 -->|選股名單| SEL
    YF --> MD
    EXCH --> MD
    MD --> GRAPH
    SOXDATA --> MACRO
    MACRO -->|防禦輪動| ALC
    L2CSV -->|基礎權重| ALC

    subgraph DPLAN["③ utils/dplan/ 組成 D-Plan"]
        S_SOURCES["sources<br/>所有原始資料的出處"]
        S_OBS["observations<br/>事實：大盤、SOX、每檔指標與前日收盤價、法說會重點"]
        S_MV["market_view<br/>大盤研判＋淨買賣方向、現金區間"]
        BB[("事實黑板（每檔一份）<br/>今日動作、選股背景、<br/>技術指標、風險訊號、衝突")]
        NARR["LLM 寫手 → 規則檢查 → LLM 審查員<br/>不過就帶原因重寫，最多 2 次<br/>（utils/dplan/inference_narrator.py，各檔平行）"]
        subgraph S_INF["inferences 推論"]
            INF_HEAD["conclusion：今日加碼／減碼…主要原因（程式組）"]
            INF_LOGIC["logic：選股背景＋技術面"]
            INF_CE["counter_evidence：反方訊號與衝突調解"]
        end
        S_DEC["decisions／no_trade_decisions<br/>動作、目標權重（官方公式反推）"]
        S_ORD["orders<br/>委託股數"]
        S_META["agent_metadata<br/>模型、時間、程式碼版本"]
    end

    ESUN -.->|出處| S_SOURCES
    FUGLE -.->|出處| S_SOURCES
    YF -.->|出處| S_SOURCES
    EXCH -.->|出處| S_SOURCES
    SOXDATA -.->|出處| S_SOURCES
    ETFDATA -.->|出處| S_SOURCES
    L2CSV -.->|出處| S_SOURCES

    MD --> S_OBS
    MACRO --> S_OBS
    PLAIN -->|法說會重點| S_OBS
    L2CSV --> S_OBS
    ETFDATA -->|擁擠度| S_OBS

    MD -->|0050 漲跌| S_MV
    MACRO --> S_MV
    ALC -->|配置結果| S_MV

    ALC -->|調整原因紀錄| INF_HEAD
    STR -->|賣出訊號、停損| INF_HEAD
    ALC -->|今日動作（最高事實）| BB
    STR -->|訊號方向、信心度（不含原文）| BB
    MD -->|技術指標| BB
    PLAIN -->|白話總結、風險提醒| BB
    ETFDATA -->|擁擠度| BB
    BB --> NARR
    NARR -->|通過| INF_LOGIC
    NARR -->|通過| INF_CE

    ALC --> S_DEC
    ALC --> S_ORD

    VALID{"validate_dplan<br/>schema v4.3、引用鏈、持股覆蓋、<br/>官方公式、超賣（資料包庫存）、合規"}
    DPLAN --> VALID
    FILE[("reports/作業日/D-Plan_團隊_日期.json")]
    VALID -->|通過才寫檔| FILE

    subgraph USE["④ 誰會讀 D-Plan"]
        ORG["主辦方<br/>收件檢核、抽檢推論"]
        SETTLE["計畫紀錄 → settle.py<br/>照實際委託結算"]
        DASH["儀表板「交易決策」分頁<br/>顯示理由鏈"]
        TRACK["繳交進度統計"]
    end
    FILE --> ORG
    FILE --> SETTLE
    FILE --> DASH
    FILE --> TRACK
```

### D-Plan 裡的文字欄位，分別由誰產生

| D-Plan 裡的文字 | 由誰產生 | 是不是 LLM 寫的 | 什麼時候產生 |
|---|---|---|---|
| 推論 conclusion（今日加碼…主要原因…） | `utils/dplan/reasoning.py`，讀 Allocator 的調整紀錄（`AllocationTrace`） | 否，程式組句（全是事實） | 每天 |
| 推論 logic（選股背景＋技術面） | `inference_narrator` 依事實黑板撰寫 | 是（規則檢查＋LLM 審查） | 每天 |
| 推論 counter_evidence（反方訊號與衝突調解） | 同上 | 是（同上） | 每天 |
| 大盤研判（market_view 的 logic、counter_evidence） | `market_view_narrator` 依大盤黑板撰寫；regime／stance／posture 由程式決定 | 是（規則檢查＋LLM 審查，不過退回模板） | 每天 |
| observations 的事實 | `utils/dplan/evidence.py`，讀 market_data、Layer2、法說會重點 | 否（法說會重點是 Layer3 從原文擷取） | 每天 |

推論的 logic / counter_evidence 由 LLM 寫手根據「事實黑板」撰寫：黑板只收結構化事實（今日動作、
權重、技術指標數值與條件是否成立、Strategist 訊號方向、Layer3 白話總結、擁擠度、SOX），上游的原文
不進來；「今日動作」是不可推翻的最高事實，技術訊號方向跟它不同時，黑板會標出衝突，要求寫在反方訊號裡調解。
寫完先過規則檢查（「今日＋動詞」不能違背動作、數字只能照抄黑板、不能有內部用語），再交 LLM 審查員
比對（只回 YES／NO: 原因）；不過就帶原因重寫，最多 2 次，仍不過的那檔退回程式模板
（標題句＋Layer3 白話總結，反方訊號留空；2026-10-14 起不再拼 Strategist 原文，原本 33 條程式用語替換規則與門檻版反方訊號已刪除）。每檔用了哪一版記在
`logs/inference_narration_日期.json`。`validate_dplan` 寫檔前再查一次 conclusion 的方向跟 decisions 一致。
