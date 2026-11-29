# 台股主動式 ETF Agent

> AI CUP 2026「Agent 基金經理人」參賽系統（TEAM_11009）

用 **10 億元虛擬本金**在台股選股，每天自動產出一份投資決策報告（D-Plan）並繳交。

**核心設計：買賣、權重、股數全由程式規則算出；LLM 只負責寫說明文字。**
LLM 出錯時退回模板文字，不會影響交易。

---

## 成績（截至 2026-11-27 收盤）

| 項目 | 數字 |
|---|---|
| 資產規模 | **8.51 億**（本金 10 億） |
| 累積報酬 | **−14.85%** |
| 同期大盤 | 加權指數 −14.73%、0050 −13.32% |
| 排名 | 列入排名 346 隊中第 **100** 名；社會組第 **20** 名 |

- 參賽 659 隊；交滿 22 個交易日才列入排名。
- 比賽期間（10/27–11/27）大盤從 46,096 點跌到 39,308 點。

---

## 比賽的難處

| 限制 | 違反的後果 |
|---|---|
| 每天 08:55 前繳交 D-Plan | 未繳記警告一次 |
| 持股 20–30 檔、單股 ≤10%、現金 <25% | 當天交易作廢、記警告 |
| 警告累積 3 次 | **取消資格** |

所以系統的優先順序是：**先不違規，再拚報酬**。

---

## 架構總覽

系統分三段，每天循環一次：

```mermaid
flowchart LR
    W["① 每週選股<br/>150 檔 → 20–30 檔"]
    D["② 每晚決策<br/>6 個 Agent 產出 D-Plan"]
    U["人工繳交<br/>08:55 前"]
    S["③ 收盤結算<br/>匯入主辦方資料包"]

    W -->|候選名單| D
    D --> U
    U -->|當天以均價成交| S
    S -->|最新持股、跨天記憶| D
```

| 段落 | 什麼時候跑 | 做什麼 |
|---|---|---|
| ① 每週選股 | 週五晚 | 基本面、多因子、法說會篩出候選名單 |
| ② 每晚決策 | T-1 晚上 | 決定 T 日買賣，產出 D-Plan |
| ③ 收盤結算 | T 日收盤後 | 依實際成交更新持股與記憶 |

---

## 每晚決策：6 個 Agent 的流水線

```mermaid
flowchart LR
    SEL["選股<br/>Selector"]
    STR["買賣訊號<br/>Strategist 🤖"]
    ALC["配置股數<br/>Allocator"]
    RSK["風險檢查<br/>Risk"]
    CMP["合規檢查<br/>Compliance"]
    META["最終決策<br/>Meta 🤖"]

    SEL --> STR --> ALC --> RSK --> CMP --> META
    RSK -.->|退件重算| ALC
    CMP -.->|退件重算| ALC
    CMP -.->|嚴重違規<br/>重新選股| SEL

    classDef llm fill:#fde7c8,stroke:#d08a2b
    class STR,META llm
```

🤖 = 會呼叫 LLM（Google Gemini）；其他都是確定性規則。

| Agent | 職責 | 用 LLM？ |
|---|---|---|
| Selector | 讀候選名單，剔除當天超買、重挫的股票 | 否 |
| Strategist | 給每檔買／賣／持有訊號 | 是；**硬停損由程式直接下** |
| Allocator | 在單股上限、現金限制內算出整張股數 | 否 |
| Risk | 5 個風險維度打分，太高就退件 | 否 |
| Compliance | 檢查 7 項比賽規則，違規就退件 | 否 |
| Meta | 最終決策；寫報告書敘述 | 敘述才用 |

- Risk、Compliance **只回報、不改數字**，由 Allocator 重算，責任不會混在一起。
- 退件有次數上限，避免無限迴圈。

---

## LLM 怎麼被管住

LLM 只拿到程式算好的事實，寫完要過兩道檢查：

```mermaid
flowchart LR
    F["程式算出的事實<br/>股數、權重、指標"]
    W["LLM 寫說明 🤖"]
    C["規則檢查<br/>＋ LLM 審查 🤖"]
    T["退回程式模板"]
    V{"官方格式驗證"}
    OUT["D-Plan 寫檔"]

    F --> W --> C
    C -->|通過| V
    C -->|重寫 2 次仍不過| T --> V
    V -->|通過才寫出| OUT

    classDef llm fill:#fde7c8,stroke:#d08a2b
    class W,C llm
```

| 檢查 | 擋什麼 |
|---|---|
| 規則檢查 | 數字跟事實不符、方向跟實際買賣相反 |
| LLM 審查 | 推論與事實矛盾 |
| 官方格式驗證 | 格式錯、引用斷鏈、超賣、違反硬規則 |

---

## 一天的作業時間線

| 時間 | 步驟 | 指令 |
|---|---|---|
| T-1 19:00 後 | 下載主辦方資料包，結算當天 | `settle.py` |
| T-1 晚上 | 產出 T 日 D-Plan | `main.py` |
| T 日 08:55 前 | 人工核對庫存後上傳 | — |
| T 日盤中 | 主辦方以當日均價成交 | — |

---

## 工程實務

| 做法 | 內容 |
|---|---|
| 自動化測試 | **694 個**測試，約 10 秒跑完；不碰外部 API |
| 策略回放 | 改買賣邏輯前，用當天真實持股與指標比對新舊結果 |
| 架構決策紀錄 | 13 份 ADR，記錄為什麼這樣設計 |
| 可追溯 | 每份 D-Plan 記錄產生它的程式版本（git commit） |
| 異常事件檔 | 每晚把異常寫成事件，判斷能不能上傳 |

**資料權威**：價格以證交所、櫃買中心為準；帳本以主辦方資料包為準。
yfinance 遇到休市日會悄悄回傳舊價，所以只拿來算技術指標。

### 實戰踩過的坑

| 問題 | 怎麼解 |
|---|---|
| 配置步驟互相推翻，例如停損隔天又買回 | 限制集中成一本「限制帳」，Allocator 單點求解（ADR-0013） |
| 大跌日安全閥把候選池清空，只剩 17 檔 | 大跌日放寬門檻，不足時回頭重新選股（#41） |
| LLM 撰寫最長花 12 分鐘，有漏交風險 | 平行撰寫、每次呼叫設逾時與總時間上限 |

---

## 技術棧

Python 3.10 · LangGraph · Google Gemini · pandas · yfinance · Streamlit · pytest

---

## 怎麼跑

```bash
PY=/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3
$PY -m pip install -r requirements.txt
cp .env.example .env   # 填 GOOGLE_API_KEY、TEAM_ID

# 每晚：先結算今天，再寫明天
$PY settle.py --mode formal --date 2026-10-27
$PY main.py   --mode formal --date 2026-10-28

# 測試帳戶（資料寫到 data/test、logs/test、reports/test）
$PY settle.py --mode test --date 2026-10-22
$PY main.py   --mode test --date 2026-10-23

# 儀表板、測試
$PY -m streamlit run dashboard/app.py
$PY -m pytest
```

主要產出在 `reports/{作業日}/`：D-Plan JSON（通過官方 schema v4.3 才寫出）與決策報告書。

---

## 想看更多

| 想知道 | 看哪裡 |
|---|---|
| 模組細節、檔案、循序圖 | [docs/architecture.md](docs/architecture.md) |
| 比賽規則、策略定位 | [CONTEXT.md](CONTEXT.md)、[docs/context/](docs/context/) |
| 為什麼這樣設計 | [docs/adr/](docs/adr/) |
| 待辦 | GitHub Issues（規則見 [docs/issue_rules.md](docs/issue_rules.md)） |
