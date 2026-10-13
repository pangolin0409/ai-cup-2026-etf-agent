# 台股投資組合 AI Agent（最簡單 LangGraph 版本）

這個範例用最簡單的方式示範如何用 LangGraph 建一個投資組合 AI Agent。

## 功能

- 模擬取得台股行情
- 讀取投資組合
- 利用簡單規則分析持倉表現
- 產生投資建議

## 目錄結構

```bash
.
├── app
│   └── main.py
├── requirements.txt
├── README.md
└── .venv
```

## 執行步驟

```bash
cd /Users/gordonfang/Documents/GitHub/ai_agent_invest_profolio
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app/main.py
```

## 這個小範例的重點

- `StateGraph`：把流程變成一張圖
- `START` / `END`：定義流程起點與終點
- `TypedDict`：定義狀態（state）
- `node`：每個步驟都是一個函式

## 下一步可以擴充

1. 連接真實股價 API（如 yfinance 或 台灣證券資料）
2. 加入 LLM（OpenAI / Azure OpenAI）做文字分析
3. 增加風險評估與資產配置建議
4. 加入記憶體與工具節點（tools）
5. 做 portfolio optimizer 或 rebalancing logic

## 你可以先練習的題目

- 讓 AI Agent 支援「買入 / 持有 / 賣出」判斷
- 讓每個股票都可以輸入「價格、漲跌、EPS、ROE」
- 加入使用者偏好，例如「保守 / 穩健 / 激進」
- 把這個流程改成多輪對話式 agent

---

這是最簡單版本，目標是先讓你跑通 LangGraph 的基本模式，之後再慢慢升級成更完整的投資助理。

---

## 台股量化投資 AI Agent 系統（MVP）

依照 `dev_requirement.txt` 開發的完整版多 Agent 系統，Phase 1 MVP 已完成：
7 個 Agent（Selector / Strategist / Allocator / Risk Checker / Compliance
Checker / Meta Agent，外加 Orchestrator）串成一條可執行的每日決策 pipeline。

**架構決定**（開發前已與需求方確認）：
- Selector / Allocator / Risk Checker / Compliance Checker / Meta Agent 的決策
  數字全部是確定性 Python 規則運算（對應 `prompts/*.txt` 裡的公式），不呼叫
  LLM，方便重現與驗證。
- 只有 Strategist 的訊號理由、Meta Agent 報告書的開場摘要，會在設定
  `GOOGLE_API_KEY` 時呼叫 Gemini 潤飾文字；沒有 API key 或呼叫失敗時自動
  退回樣板文字，不影響數字結果。
- `data/candidate_pool.json`、`data/historical_sharpe.json` 目前是 12 檔的
  placeholder 範例資料，需要之後換成正式的 150 檔候選清單與真實歷史夏普值。

### 執行方式

```bash
# 開發環境：conda profolio（dev_requirement.txt 指定）
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pip install -r requirements.txt

# 每天晚上：先結算今天（T），再寫明天（T+1）的 D-Plan
# 正式：後台「文件繳交」頁下載資料包（約 19:00 後產生）
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 settle.py --datapack ~/Downloads/<資料包>.json
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 main.py --date 2026-10-28

# 練習：沒有主辦方資料包，settle.py 自己模擬結算後產生模擬資料包，走同一套匯入流程
TEST_MODE=true /Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 settle.py --date 2026-10-27
TEST_MODE=true /Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 main.py --date 2026-10-28
```

資料包（`official_doc/DataPack_規格書_v4.3.md`）是主辦方的前日結算：股數、現金、可交易淨值以它為準，
成本價、持有天數等策略用的欄位沿用自己的紀錄；匯入時會列出跟自己模擬的差異，並提示前一天的委託是否成交或整批作廢。

寫 D-Plan 與結算分兩支執行：D-Plan 必須在 T 開盤前繳交，用 T-1 交易所收盤價算委託股數；
主辦方以 T 日成交均價撮合，這個價格 T 收盤後才存在。`main.py` 執行前會檢查持倉已經結算到前一個交易日。

`main.py` 執行完會產生：
- `logs/daily_log_{date}.json`：每個 Agent 的執行記錄、每次反饋迴圈
- `reports/decision_report_{date}.txt`：8 個部分的決策報告書
- `reports/D-Plan_{team_id}_{date}.json`：每日繳交物（通過官方 schema v4.3 驗證才寫出）
- `data/plan_records/plan_{date}.json`：留給 `settle.py` 結算用的計畫紀錄

`settle.py` 執行完會更新 `data/current_portfolio.json`，存一份到 `data/portfolio_history/`，資料包另存到 `data/datapacks/`。

```bash
# 唯讀儀表板（持股明細、淨值走勢、產業分布、當日 D-Plan、合規追蹤；練習／正式分開）
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/streamlit run dashboard/app.py
```

### 目錄

```
config/      設定與規則常數（config/settings.py）
agents/      7 個 Agent（純函數 + Agent 類別）
utils/       市場數據、Gemini 客戶端、日誌、驗證器
orchestrator.py   LangGraph 流程編排（含 Layer 1/2/3 反饋迴圈）
main.py            每日寫 D-Plan（T 開盤前）
settle.py          每日結算（T 收盤後）
dashboard/         唯讀儀表板（Streamlit）
data/              候選股池、歷史夏普值、目前持倉（目前是 placeholder）
prompts/           7 個 Agent 的原始需求 prompt（agents/ 的邏輯依此轉譯）
```

### Phase 2（尚未開始，依開發計畫分階段進行）
- `tests/`：涵蓋 spec 7.1/7.2 的單元測試與整合測試（含反饋迴圈、最大迭代次數）
- 正式 150 檔候選池與歷史夏普值資料
- 部署腳本（crontab）、監控告警、完整開發者文件
