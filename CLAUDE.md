# 台股主動式 ETF Agent - 開發指南
維護人：Gordon Fang
背景見 @CONTEXT.md；架構決定見 `docs/adr/`。

## 寫碼規則

寫碼、審 diff、驗收重構前，先讀 `docs/style.md`。

| 硬規則 | 做法 |
|---|---|
| **尺寸** | 函數 ≤50 行；模組超過 500 行就提出拆分 |
| **錯誤與 log** | 不吞錯，要留原因；`agents/`、`utils/` 不用 `print`，改寫 `RunEventLog` |
| **依賴單向** | `utils/` 不 import `agents/`；共用函數往下移 |
| **註解不寫修正史** | 寫為什麼；發現經過放 commit、ADR、issue |

- 既有違規由重構總單（#32）處理。
- 只改本次任務碰到的地方，不要順手改。

## 測試與驗證

### 跑測試
- 指令：`/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pytest`
- 範圍：`test/` 與 `stock_selection/` 一起跑，約 6 秒。

測試不碰外部：

| 不要碰 | 改用 | 為什麼 |
|---|---|---|
| Gemini | `test/conftest.py` 的 `StubGeminiClient` | 真呼叫慢、不穩、結果不固定 |
| `data/` 追蹤檔、網路、報告書 | stub 掉或寫到 `tmp_path` | 曾在 repo 根目錄累積 `fake_report.txt`（#17） |

- 測試輸入用 `make_indicators()`（`test/conftest.py`）組。
- 測試編號沿用 `ALO-01`、`INTG-13` 這類前綴往下編。

### 計算公式驗證
新指標或改公式，要有「已知輸入 → 手算預期值」的測試。
- 例：KD 指標（`utils/data/market_data.py` 的 `_calculate_indicators()`）。
- 給連續 9 天的 High、Low，手算 RSV、K、D，比對輸出。

### 策略改動的回放驗證
適用：會改買賣決策的改動（issue 標 `策略`、`需回測`）。
- 上線前，由使用者下 `/strategy-replay [N]`。
- 它比對 `main` 與工作目錄（`strategy_replay.py`），以下規則已內建：

| 規則 | 為什麼 |
|---|---|
| 用當天實際的指標（`logs/daily_log_*.json`），不重抓 yfinance | 重算的數字可能對不上正式執行 |
| 起點用當天真實持股，不從空手開始 | 空手測不到停損、超買、趨勢反轉 |
| 不用 T 日以後的資料 | 避免偷看未來 |

- 結果整理成「改前 vs 改後」表：交易筆數、來回交易、交易成本、淨值差異。
- 經使用者確認才上線。

### 多日／跨模組測試
改買賣或配置邏輯，還要一條「連跑多天」或「跨模組」測試：
- **連續 N 天成立**：斷言只觸發一次（或照設計遞減）。
- **串過下游**（Strategist → Allocator → Compliance）：檢查不變量。
- 不變量清單：`docs/adr/` 的不變量 ADR（待建）。

## 未來擴展指南

| 要加什麼 | 放哪 | 規則 |
|---|---|---|
| 新技術指標 | `utils/data/market_data.py` 的 `_calculate_indicators()` | 週期參數放 `settings`「技術指標參數」區 |
| 買賣規則 | `agents/strategist.py` 的 `evaluate_*` 純函數 | 硬停損由程式直接下單，不經 LLM |
| 新門檻或參數 | `config/settings.py` 對應區塊 | 註解寫來源：官方規則、公告日期，或回放日期與結果 |
| 風險維度 | `agents/risk_checker.py` | 只回報分數，不改權重；由 Allocator 重算（`docs/architecture.md` §2） |
| 合規規則 | `agents/compliance_checker.py` | 只回報違規，不改權重；同上 |
| 交易成本 | `settings`「交易成本」區 | Allocator 與 Compliance 共用，不在各處寫死 |
| D-Plan 說明文字 | `utils/dplan/inference_narrator.py`、`utils/dplan/market_view_narrator.py`；提示詞在 `prompts/` | 數字來自程式（黑板），LLM 只寫說明；失敗退回模板，仍要過官方 schema |

架構或決策有變動時：
- 同步 `docs/architecture.md`、`CONTEXT.md`／`docs/context/`。
- 重大決定寫成 ADR（`docs/adr/`）。

## 待辦與 Issue 規則

規則見 `docs/issue_rules.md`。重點：

| 時機 | 要做的事 |
|---|---|
| 開 session | 先看 `gh issue list`；一個 session 處理一張 |
| 結束 session | 在 issue 留言寫進度 |
| commit | 訊息附編號，例：「冷卻期 (#5)」 |
| 做完 | 附證據（測試、真實資料重跑數字）；**使用者確認才關閉** |
| 10/27 開賽後 | 只修 `bug`；`策略` 類要先回測、經使用者確認才上線 |

## 工作原則

**1. 用真實數字說話**
- 提案或解釋量化規則前，先用真實資料跑一次。
- 把算出來的數字整理成表格，不要只靠推理。
- Why：Active Share 公式第一版沒實測，覆核才發現用錯。

**2. 改買賣／配置前，先想兩件事**

| 檢查 | 要問的問題 |
|---|---|
| **連續天數** | 條件連續多天成立，每天重算會不會重複觸發？ |
| **上下游** | Selector → Strategist → Allocator → Risk → Compliance → Meta → D-Plan／`settle.py`，誰也讀或改同一部位？ |

- Why：同類 bug 修了 6 次，每次只修症狀所在模組（#25、#26）。

**3. 同類錯誤第二次出現，就停手**
- 先找共同結構，別再逐一修改。
- 找到後，提出 1–2 個框架選項與取捨，由使用者決定。
- 框架優先：處理集中在一處，例外才寫死。

## 回報法度（對話回覆、GitHub issue／留言一律適用）

使用者 2026-10-16 制定。舊版 #4 內文是寫給 Claude 自己的筆記，使用者讀起來「很多符號要記憶、抓不到重點」。

1. **視覺金字塔**：有圖用圖 > 沒圖用表 > 列點 > 一句一列。禁止長文。
2. **記憶容量**：每個清單或段落 ≤3 項；每句 ≤20 字（inline code 不計入字數）。
3. **特徵偵測**：關鍵字、核心實體加粗；變數、檔名、指令一律用 inline code。
4. **結論定錨**：不寒暄；第一句就是核心答案。
5. **細節分流**：GitHub 用 `<details>` 摺疊；對話放最下方，用分隔線或引言區塊隔開。
6. **人本**：依使用者當下疲勞度、急迫性調整。
7. **0.5 秒導航**：掃一眼就知道要幹嘛。
8. **語言**：一律用繁體中文；沒有使用者允許，不可切換其他語言。
   - Why：2026-10-16 #22 有一次回覆突然改成英文，使用者明確禁止。

- 固定結構：重點 → 要檢核的事 → 需要你決定 → 細節（摺疊／置底）。
- 超過 3 項時按時間或用途拆組。
- GitHub 可用 mermaid 圖；終端機不渲染圖，改用表。範例見 #4 內文。
