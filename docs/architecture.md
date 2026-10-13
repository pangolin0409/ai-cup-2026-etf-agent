# 系統架構

> 依 2026-10-12（分支 `dplan-schema-v4.2`，拆成寫 D-Plan／結算兩段之後）的程式碼整理。
> 架構有變動時請一併更新本檔。

系統分成兩個節奏不同的部分：

- **每週選股**（`stock_selection/`）：Layer1 → Layer2 → Layer3 決定「哪些股票值得持有」，大約一週跑一次，產出候選名單。
- **每日決策**分兩段，配合比賽時程：
  - `main.py`（T-1 晚上～T 開盤前）：用 T-1 收盤後的資料跑 `orchestrator.py`，寫出 D-Plan 與計畫紀錄，**不動持倉**。
  - `settle.py`（T 收盤後）：照實際繳交的 D-Plan 委託，用 T 日成交均價結算、回寫持倉。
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
    end

    subgraph WEEKLY["每週選股 stock_selection/"]
        L1["run_layer1.py<br/>基本面硬濾網"]
        L2["run_layer2.py<br/>動能／法人籌碼／營收加速度打分"]
        L3["run_layer3.py<br/>Stage1 總經旗標 + Stage2 跨股排序<br/>裁切到 20–30 檔"]
        L1 --> L2 --> L3
    end

    subgraph DAILY["寫 D-Plan main.py（T 開盤前）"]
        PRE["前置作業<br/>交易日檢查、持倉已結算到 T-1、<br/>更新 ETF 持股、SOX risk-off"]
        GRAPH["LangGraph Orchestrator<br/>（見第 2 節）<br/>委託股數用交易所 T-1 收盤價"]
        POST["後置作業<br/>D-Plan 產生與驗證、計畫紀錄、<br/>跨日合規追蹤"]
        PRE --> GRAPH --> POST
    end

    subgraph SETTLE["結算 settle.py（T 收盤後）"]
        STL["照繳交的委託成交<br/>T 日均價成交、T 收盤價算淨值<br/>無成交價＝未成交"]
    end

    subgraph STORE["本地狀態檔"]
        SEL[("stock_selection/output/<br/>layer2_candidates.csv<br/>layer3_final_selection.json<br/>layer3_stage2_result.json")]
        PORT[("data/current_portfolio.json<br/>data/portfolio_history/")]
        PLAN[("data/plan_records/<br/>plan_&lt;date&gt;.json")]
        TRACK[("超限寬限期、risk-off 狀態、<br/>警告紀錄、Active Share 連續天數")]
        ETF[("data/active_etf_holdings.json")]
    end

    subgraph OUT["產出 reports/"]
        DPLAN["D-Plan_&lt;team&gt;_&lt;date&gt;.json<br/>（官方 schema v4.3 驗證）"]
        RPT["decision_report_&lt;date&gt;.txt"]
        LOG["每日執行日誌"]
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
    ETF --> GRAPH
    YF --> GRAPH
    TWSE & TPEX --> GRAPH
    GEM --> GRAPH
    TRACK <--> PRE
    TRACK <--> POST

    POST --> DPLAN & RPT & LOG
    POST --> PLAN
    PLAN --> STL
    TWSE & TPEX --> STL
    STL --> PORT

    SUBMIT["人工繳交<br/>（先到後台庫存明細核對賣出股數）"]
    DPLAN --> SUBMIT
```

---

## 2. LangGraph 節點與反饋迴圈

`orchestrator.py` 的 `build_orchestrator()` 組出來的圖。只有 Strategist 與 Meta Agent 會呼叫 LLM，其他節點都是確定性規則。

```mermaid
flowchart TD
    START((START)) --> LMD["load_market_data<br/>候選池 + 持股的技術指標、大盤狀態"]
    LMD --> SEL["Selector<br/>讀 Layer3 名單，套當日安全閥<br/>（超買、近 3 日重挫），不足就遞補"]
    SEL --> STR["Strategist 🤖<br/>BUY / HOLD / SELL 訊號<br/>硬停損由程式直接下，不經 LLM"]
    STR --> ALC["Allocator<br/>Layer2 分數加權配置、整張股數、手續費／證交稅"]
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

### 3.1 寫 D-Plan：`main.py --date T`（T-1 晚上～T 開盤前）

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant M as main.py
    participant ETF as update_active_etf_holdings
    participant MR as macro_risk_signals
    participant G as Orchestrator（LangGraph）
    participant A as Agents
    participant D as dplan_writer
    participant S as settlement
    participant T as 跨日追蹤

    U->>M: python main.py --date T
    M->>M: 週末／休市日檢查（不是交易日就結束）
    M->>ETF: 從 Fundmeow 更新主動型 ETF 持股
    Note right of ETF: 失敗只印警告，沿用舊資料
    M->>M: 讀 current_portfolio、候選池、超限寬限期追蹤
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

    M->>M: 寫 decision_report_{date}.txt
    M->>D: build_dplan(final_state)
    M->>D: validate_dplan（官方 schema → 引用鏈、覆蓋、超賣、硬規則）
    alt 驗證通過
        D-->>M: 寫 reports/D-Plan_{team}_{date}.json
    else 驗證失敗
        D-->>M: DPlanValidationError（只記錄，不寫檔）
    end
    M->>S: 存計畫紀錄 plan_{date}.json（盤前持倉、繳交的委託；沒寫出 D-Plan＝無委託）
    M->>M: 儲存超限寬限期、risk-off 狀態、日誌
    M->>T: 繳交進度、警告累計、Active Share 連續天數
    T-->>M: 摘要（附加到報告書第 9 節）
    M-->>U: 印出路徑、提醒到後台核對庫存、提醒收盤後結算
```

### 3.2 結算：`settle.py --date T`（T 收盤後）

```mermaid
sequenceDiagram
    autonumber
    actor U as 使用者
    participant ST as settle.py
    participant S as settlement
    participant X as TWSE／TPEx
    participant PW as portfolio_writer

    Note over U,ST: 正式：settle.py --datapack 檔案（主辦方資料包）／練習：settle.py --date T（自己模擬後產生資料包）
    U->>ST: python settle.py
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
        ST->>PW: 寫 current_portfolio.json + portfolio_history/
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
| Allocator | `agents/allocator.py` | 否 | 權重 → 整張股數、交易成本、反饋調整 |
| 結算 | `settle.py`、`utils/settlement.py`、`utils/portfolio_writer.py` | 否 | 照繳交的委託以 T 日均價成交，回寫持倉 |
| Risk Checker | `agents/risk_checker.py` | 否 | 5 個風險維度 |
| Compliance Checker | `agents/compliance_checker.py` | 否 | 7 項競賽規則 |
| Meta Agent | `agents/meta_agent.py` | 敘述文字才用 | 最終決策、報告書 |
| D-Plan writer | `utils/dplan_writer.py` | 否 | 組出引用鏈，以官方 schema 驗證 |

### 練習與實驗（不走正式繳交）

- **練習**：`TEST_MODE=true` 跑同一套 `settle.py` → `main.py`，資料在 `data/test`（含 9/21–10/8 原雙軌 A 組的持倉，可在儀表板「練習」模式查看）。舊的 9/8–9/21 練習資料封存在 `data/test_archive_0921`。
- `run_shadow_b.py`：B 組跳過 Layer3、只用 Layer2 排序，和正式持倉每天平行對照。透過 `run_pipeline()` 的 `selector_agent` 注入選股來源，Strategist 以後的流程完全相同；回放的是已收盤的日子，傳 `settle_immediately=True` 當場結算。
- `run_dual_track.py`（乾淨雙軌）已於 2026-10-12 退役。
