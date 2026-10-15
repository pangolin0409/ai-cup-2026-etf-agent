# Taiwan Stock Backtest Module - Development Style Guide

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

# ✅ 易讀（見 strategy.py 實際做法）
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

```
app/practice/invest/
├── strategy.py           # 技術指標計算（MA、KD 等）
├── backtest.py          # 回測執行引擎
├── indicators/          # 指標庫（未來擴展）
│   ├── moving_average.py
│   ├── momentum.py
│   └── volatility.py
├── models/              # 數據模型
│   ├── trade.py         # 交易對結構
│   └── portfolio.py     # 組合狀態
└── utils/              # 輔助工具
    ├── validators.py    # 數據驗證
    └── formatters.py    # 輸出格式化
```

當前只有 `strategy.py` 和 `backtest.py`，滿足 MVP 需求。擴展時按上述結構分裂。

---

## 當前模組責任

### strategy.py - 技術指標計算
- **輸入**：完整 K 線 DataFrame（Open, High, Low, Close, Volume）
- **輸出**：action 信號 Series（'buy', 'sell', 'hold'）
- **職責**：
  - 計算所有技術指標（MA、KD、動態邊界）
  - 根據指標組合決策 action
  - **不涉及**：交易執行、資金管理、績效計算

**設計原則**：
- `analyze_stock()` 是純函數：相同輸入 → 相同輸出，無副作用
- 所有計算步驟可獨立驗證（有單元測試覆蓋）
- 參數化指標週期（`ma_short=20`, `ma_long=60`, `kd_lookback=120`），支持回測調參

### backtest.py - 回測執行引擎
- **輸入**：股票列表、時間範圍、初始金額
- **輸出**：績效指標（報酬率、勝率、夏普比率）、交易明細
- **職責**：
  - 加載歷史數據
  - 一次性預計算指標（性能優化：避免每天重新計算）
  - 模擬交易執行
  - 計算績效指標

**設計原則**：
- 熱身期（60 天）與交易期分離
- 交易對記錄完整（買入價、賣出價、報酬率）
- 勝率基於交易對而非股票維度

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

### 計算公式驗證
每個新指標都應有驗證：
```python
# 例：KD 指標驗證
# 已知輸入：連續 9 天的 High=[100,101,102,...], Low=[90,91,92,...]
# 預期 RSV = 某個值
# 驗證 analyze_stock() 輸出是否符合
```

### 回測邏輯驗證
- 熱身期（Day 1-60）無交易
- Day 61+ 根據信號買賣
- 勝率 = 獲利交易 / 總交易對

---

## 未來擴展指南

當加功能時，保持這些原則：

1. **新指標**：加到 `strategy.py`，保持 action 信號格式不變
2. **新風險指標**（最大回撤、索提諾比率）：加到 `backtest.py`，不影響交易邏輯
3. **參數優化**：將硬編碼改成參數（見 `ma_short`, `kd_lookback`）
4. **交易成本**：新增費用計算函數，在 backtest 中調用，不改變核心邏輯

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
