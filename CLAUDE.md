# 台股主動式 ETF Agent - 開發風格指南

專案背景（比賽目的、限制、架構、目前問題）見 @CONTEXT.md；架構決定見 `docs/adr/`。

## 核心原則

### 1. Clean Code
- **函數職責單一**：一個函數只做一件事（計算、數據加載、交易邏輯各自分離）
- **易讀的名稱**：變數和函數名要讓人一眼看懂意圖，不要縮寫（`buy_price` 不 `bp`）
- **無副作用**：純函數優於有狀態的函數
- **短函數優於長函數**：超過 50 行就考慮拆分

### 2. 計算公式 - 人類可讀
計算邏輯應該**直白映射到數學公式**，讓非程序員也能驗證：

```python
# ❌ 難讀
k = sum([max(c[i]-min(l[i:i+9]), 0) / (max(h[i:i+9])-min(l[i:i+9])) * 100 for i in range(len(c))])

# ✅ 易讀
lowest_low = low_series.rolling(window=9).min()
highest_high = high_series.rolling(window=9).max()
rsv = 100 * (close - lowest_low) / (highest_high - lowest_low)
k_line = rsv.ewm(com=2).mean()
```

**規則**：
1. 每個中間步驟都用有意義的變數名
2. 註解說明數學含義（如「RSV = 相對強度值」）
3. 避免深度嵌套的表達式

### 3. 模組化設計

架構與各模組職責見 `docs/architecture.md`。

---

## 代碼風格規則

### 1. 變數命名
```python
# ✅ 好
close_price = df['Close']
ma_short = close.rolling(20).mean()
kd_upper_bound = df['K'].quantile(0.9)
buy_price_history = {}

# ❌ 避免
cp = df['Close']
sma = close.rolling(20).mean()
upper = df['K'].quantile(0.9)
bph = {}
```

### 2. 計算步驟分解
```python
# ✅ 易讀
lowest_low_9d = low_series.rolling(window=9).min()
highest_high_9d = high_series.rolling(window=9).max()
raw_stochastic = 100 * (close - lowest_low_9d) / (highest_high_9d - lowest_low_9d)
k_line = raw_stochastic.ewm(com=2).mean()

# ❌ 難讀
rsv = 100 * (c - l.rolling(9).min()) / (h.rolling(9).max() - l.rolling(9).min())
K = rsv.ewm(2).mean()
```

### 3. 函數簽名要清楚
```python
# ✅ 清楚的輸入輸出
def analyze_stock(df: pd.DataFrame, ma_short: int = 20, ma_long: int = 60) -> pd.Series:
    """
    計算股票的交易信號。
    
    Args:
        df: K 線 DataFrame（必須包含 Open, High, Low, Close, Volume）
        ma_short: 短期均線天數（預設 20 日）
        ma_long: 長期均線天數（預設 60 日）
    
    Returns:
        action Series（每日的交易信號：'buy', 'sell', 'hold'）
    """

# ❌ 含糊不清
def calc(d, ms=20, ml=60):
    pass
```

### 4. 註解只說 Why，不說 What
```python
# ❌ 廢話
x = df['Close'].rolling(20).mean()  # 計算 20 天均線

# ✅ 有用
ma_short = df['Close'].rolling(20).mean()  # 20 日快速均線作為近期動能判斷

# ⭐ 更好：名稱本身就說明 What，註解補充 Why
ma_short = df['Close'].rolling(20).mean()  # 20 日快速均線反應短期動量，用於入場確認
```

### 5. 魔法數字要命名
```python
# ❌ 魔法數字
kd_upper = series.quantile(0.9)
if len(series) > 30:

# ✅ 有名稱的常數
OVERBOUGHT_PERCENTILE = 0.9
MIN_HISTORY_DAYS = 30

kd_upper = series.quantile(OVERBOUGHT_PERCENTILE)
if len(series) > MIN_HISTORY_DAYS:
```

---

## 測試與驗證

### 跑測試
- 一律用 profolio 環境：`/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pytest`（`test/` 與 `stock_selection/` 的測試一起跑，約 6 秒）。
- **不呼叫 Gemini**：Agent 建構子注入 `test/conftest.py` 的 `StubGeminiClient`，強制走規則版／模板路徑——真的呼叫既慢又不穩定，結果也不固定。
- **不碰真實資料與網路**：會讀寫 `data/` 追蹤檔、連網更新 ETF 持股、寫報告書的地方，一律 stub 掉或寫到 `tmp_path`（曾因相對路徑在 repo 根目錄累積 `fake_report.txt`，#17）。
- 技術指標用 `make_indicators()`（`test/conftest.py`）組出測試輸入；測試編號沿用 `ALO-01`、`INTG-13` 這類前綴往下編。

### 計算公式驗證
新指標或改公式時，要有「已知輸入 → 手算預期值」的測試：
```python
# 例：KD 指標驗證（指標在 utils/market_data.py 的 _calculate_indicators() 計算）
# 已知輸入：連續 9 天的 High=[100,101,102,...], Low=[90,91,92,...]
# 手算 RSV、K、D 的預期值，驗證輸出是否一致
```

### 策略改動的回放驗證
會改變買賣決策的改動（issue 標 `策略`、`需回測`），上線前要用練習期真實資料回放——由使用者下 `/strategy-replay [N]`（`strategy_replay.py`，比對 `main` 與工作目錄），規則已內建：
- **用當天實際跑出來的指標**（`logs/daily_log_*.json`），不要重抓 yfinance 重算——重算的數字可能跟正式執行時對不起來。
- **起點用當天真實的持股狀態**，不要從空手開始——空手起點幾乎測不到停損、超買、趨勢反轉等賣出訊號。
- **不能用到 T 日以後的資料**（避免偷看未來）。
- 結果整理成「改前 vs 改後」的表格：交易筆數、來回交易、交易成本、淨值差異，經使用者確認才上線。

### 多日／跨模組測試
改買賣或配置邏輯，單一函數測試不夠，還要一條「連跑多天」或「跨模組」測試：
- **同一條件連續成立 N 天**，斷言只觸發一次（或照設計遞減），不會每天重複下單。
- **串過下游**（Strategist → Allocator → Compliance），檢查不變量；不變量清單見 `docs/adr/` 的不變量 ADR（待建）。

---

## 未來擴展指南

1. **新技術指標**：在 `utils/market_data.py` 的 `_calculate_indicators()` 計算，週期參數放 `config/settings.py`「技術指標參數」區；買賣規則加在 `agents/strategist.py` 的 `evaluate_*` 純函數。硬停損一律由程式直接下單，不經 LLM。
2. **新門檻或參數**：放 `config/settings.py` 對應區塊（現金水位、配置、風險評估、合規檢查、交易成本等），註解寫來源——官方規則或公告日期、回放驗證的日期與結果。
3. **新風險維度／合規規則**：分別加在 `agents/risk_checker.py`、`agents/compliance_checker.py`，只回報分數或違規，不直接改權重；要調整由 Allocator 重算（反饋迴圈見 `docs/architecture.md` §2）。
4. **交易成本**：費率放 `config/settings.py`「交易成本」區，Allocator 與 Compliance Checker 共用，不在各處寫死。
5. **D-Plan 說明文字**：數字一律來自程式算好的事實（黑板），LLM 只負責寫說明（`utils/inference_narrator.py`、`utils/market_view_narrator.py`，提示詞在 `prompts/`）；LLM 失敗時要能退回模板，D-Plan 照常通過官方 schema 驗證。
6. **架構或決策有變動**：同步更新 `docs/architecture.md`、`CONTEXT.md`／`docs/context/`；重大設計決定寫成 ADR（`docs/adr/`）。

---

## 代碼審查清單

在改動程式碼前，檢查：
- [ ] 函數名清楚表達意圖？
- [ ] 變數名避免縮寫？
- [ ] 計算步驟可逐行驗證？
- [ ] 有多層嵌套的條件邏輯嗎？（應拆分成子函數）
- [ ] 魔法數字都有命名常數？
- [ ] 新增函數有 type hints？
- [ ] 複雜計算有中文註解說明 Why？
- [ ] 條件會不會**連續多天成立**？每天重算會重複觸發嗎？狀態存在哪、怎麼跨天？
- [ ] 上下游誰會讀或改同一個部位／狀態？它們的假設會破嗎？
- [ ] 改買賣／配置時，有「連跑多天」或「跨模組」測試檢查不變量？

---

## 參考資料

- Clean Code: Robert C. Martin
- Pandas 最佳實踐：官方文檔
- 本專案的技術指標邏輯應該能讓量化分析師看懂

---

## 待辦與 Issue 規則

待辦一律記在 GitHub Issues（`gh issue list`），規則見 `docs/issue_rules.md`。重點：
- 開新 session 先看 issue，一個 session 處理一張；結束前在 issue 留言寫進度。
- commit 訊息附 issue 編號，例如「冷卻期 (#5)」。
- 做完附證據（測試、真實資料重跑數字），**由使用者確認才關閉**。
- 10/27 開賽後只修 `bug`；`策略` 類改動要先回測、經使用者確認才上線。

---

## 工作原則

- 提案或解釋量化規則（選股、配置、合規門檻）時，**先用專案真實資料或真的跑一次流程，把算出來的數字整理成表格給使用者看**，不要只靠推理說「應該會怎樣」。
- Why：使用者只採信實際算出來的數字；Active Share 公式第一版沒實測就交出，覆核才發現用錯公式。
- **改買賣／配置前，先想兩件事**：
  - **連續天數**：條件連續多天成立時，每天從零重算會被當成新事件重複觸發。
  - **上下游**：Selector → Strategist → Allocator → Risk → Compliance → Meta → D-Plan／`settle.py`，誰也讀或改同一部位？
- Why：2026-09～10 同類 bug 修了 6 次，每次只修症狀所在模組。例：死叉每天砍 50%（10/06，3 檔少賺約 3,343 萬）；停損 -5% 每天重複砍，2303 10/07–10/12 連砍三次剩 1/8（#25）。記憶散在 6 處、上下游不互讀，修完 Strategist 後來回交易全來自 Allocator。
- **同類錯誤第二次出現，就停手找共同結構**：別再逐一修改，先問這些錯是不是同一個結構造成的。
- **找到共同結構後，邀使用者一起設計統一框架**：說明共同特徵，提出 1–2 個框架選項與取捨，由使用者決定方向。
- **框架優先於散落的修補**：把處理集中在一個地方，例外才寫死，不要在各處各自 hardcode。

---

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
