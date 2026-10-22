# 技術環境與資料來源

> 最後更新日期：2026-10-15｜回到 [CONTEXT](../../CONTEXT.md)

**摘要**：系統以 Python 撰寫，用 LangGraph 串接每日決策流程，AI 模型是 Google Gemini（比賽用 gemini-3.8-flash）。AI 只用在選股的質化判斷與各種說明文字，所有數字由程式決定，AI 失敗退回模板。最大的技術風險是**時間**：每晚從資料包出來到 08:55 截止之間要跑完結算與 D-Plan，而 AI 撰寫目前沒有逾時保護。第二大風險是**資料品質**：yfinance 會悄悄回傳舊價，所以價格與交易日改以交易所資料與交易日曆為準。

**來源**：`config/settings.py`、`.env`／`.env.example`（只看模型與隊伍代號設定）、`requirements.txt`、`utils/llm/gemini_client.py`、`utils/runtime/trading_calendar.py`、`utils/data/twse_data.py`、`utils/data/tpex_data.py`、`update_active_etf_holdings.py`、`stock_selection/fetch_earnings_calls.py`、`docs/architecture.md`、`docs/issue_rules.md`、比賽辦法 PDF、GitHub issues #1、#2、#8、#15，commit `0df8e68`、`7c7129d`、`af38f2d`。

---

## 1. 執行環境

| 項目 | 內容 |
|---|---|
| Python 環境 | conda 環境 `profolio`（Python 3.10），路徑 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`；用錯環境會出錯 |
| 主要套件 | langgraph（流程編排）、google-genai（Gemini）、yfinance、pandas、jsonschema（D-Plan 格式驗證）、streamlit（儀表板）、pytest（測試） |
| 隊伍代號 | TEAM_11009（設定檔設定；與資料包隊伍代號不符會拒絕匯入） |
| 儀表板 | Streamlit 唯讀頁面：持股明細、淨值走勢、產業分布、當日 D-Plan、合規追蹤；練習／正式分開 |

## 2. AI 模型

**結論：依任務分三級（2026-10-22 決定）。主模型 `gemini-3.8-flash`（程式內預設值仍是 3.6-flash，以 .env 為準）；只是改寫句子用 `gemini-3.5-flash-lite`；選股用 `gemini-4-argon`。**

- 認證：優先用 Google Cloud Vertex AI 服務帳號，否則用 API key。區域設 `global`（us-central1 找不到 3.8-flash）。
- AI 審查員維持主模型：它要挑錯不是改寫，實測 lite 判得較嚴、退件多。
- 模型設定：`GEMINI_MODEL`、`GEMINI_LITE_MODEL`、`GEMINI_SELECTION_MODEL`、`GEMINI_JUDGE_MODEL`（`config/settings.py`）。
- 主辦方提供 20 美元 Google Cloud 點數（限前 750 隊）。正式比賽**不使用**（使用者 2026-10-15 確認）。

**AI 用在哪裡**

| 位置 | 頻率 | 做什麼 | 模型 |
|---|---|---|---|
| Layer3 Stage1／Stage2 | 每週 | 總經旗標與法說會判斷、跨股排序 | `4-argon` |
| Layer3 白話改寫 | 每週 | 白話總結 | `3.5-flash-lite` |
| Strategist | 每天 | 買賣訊號判斷與理由（硬停損除外） | `3.8-flash` |
| Meta Agent | 每天 | 報告書敘述 | `3.5-flash-lite` |
| 推論寫手＋審查員 | 每天、每檔 | D-Plan 推論的邏輯與反方訊號 | `3.8-flash` |
| 大盤研判寫手＋審查員 | 每天 | D-Plan 大盤研判說明 | `3.8-flash` |

**成本**（2026-10-22 用實際 prompt 估，Vertex `global` 標準價）：每天約 $0.17；每週選股約 $0.94。`4-argon` 優惠價到 11/30，12/1 起漲一倍（每週約 $1.85）；`3.8-flash` 2027/1/1 起也漲一倍。

所有數字與最終決定由程式算出；AI 不可用、格式錯誤或沒過檢查時一律退回模板文字。

## 3. 時間成本

| 情境 | 耗時 |
|---|---|
| 正常（6 條平行、24 次呼叫） | 36.5 秒 |
| 預估正常（約 66 次呼叫） | 1.5–2 分鐘 |
| 10/13 重跑 | 891 秒 |
| 10/14 正式執行 | 14 分鐘，其中文字撰寫 12 分 2 秒；Meta Agent 單次呼叫從 17 秒變 65 秒 |

目前每次 AI 呼叫只有網路層重試（等 2／4／8 秒），**沒有單次逾時與總時間上限**。計畫：單次 60 秒、文字撰寫總上限 5 分鐘，超時段落退回模板（#2）；之後再實測分批呼叫（#15）。

## 4. 資料來源

| 來源 | 提供什麼 | 注意事項 |
|---|---|---|
| yfinance | 個股 K 線、0050、費城半導體指數（^SOX） | **休市日或漏資料時會悄悄回傳舊價、不報錯**；除權息前後可能與交易所不一致 |
| 證交所／櫃買中心 | 前日收盤價、當日成交均價（含盤後定價）、月營收 | 價格的權威來源 |
| 交易日曆（自維護休市日清單） | 決定「前一交易日」 | 每年人工維護；到 11/27 已由使用者核對無誤 |
| Fundmeow | 主動 ETF 持股（Active Share 比對用） | 每天自動更新，失敗沿用舊檔（10/08 前改自 wantgoo，更早是人工快照） |
| 富果 Fugle 部落格 | 法說會原文 | 同代號有多份時可能抓到舊檔（已知） |
| 玉山銀行 2026Q4 市場投資展望（9/21） | Layer3 總經背景 | 固定一份 |
| 主辦方資料包 | 持股、現金、可交易淨值、前日委託結果 | 帳本權威 |

**價格與交易日原則**（10/12–10/15 陸續定案）：前一交易日由交易日曆決定；前日收盤價、成交均價以交易所為準；個股或 0050 缺 K 棒時用交易所行情補，補不到就排除或標「資料未取得」，**不拿更舊的日子充數**。

## 5. 驗證與測試

- D-Plan 雙層驗證（官方格式＋語意），不過不寫檔，見 [dplan_and_settlement](dplan_and_settlement.md) §4。
- pytest 測試 369 筆全過（#1 留言），全部離線，以假的 AI 回應取代真實呼叫。
- 改完程式自動跑測試的機制尚未建立（#8）。

## 6. 工作規則

- 待辦一律記在 GitHub Issues，格式與標籤見 [docs/issue_rules.md](../issue_rules.md)。
- **10/27 起凍結**：只修 bug；策略改動要附回測結果，經使用者確認才上線。

## 7. 待確認


（目前沒有）
