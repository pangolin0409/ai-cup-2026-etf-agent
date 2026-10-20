# 寫碼風格

**什麼時候讀**：寫碼前、審 diff 時（對照 §9 清單）、重構驗收時。
**優先序**：`CLAUDE.md` 的硬規則 > 本文件。既有程式碼的違規由重構總單處理，不要順手大改。

---

## 1. 命名

| 規則 | ✅ | ❌ |
|---|---|---|
| 不縮寫，看名字就懂意圖 | `buy_price_history` | `bph` |
| 函數名是動詞＋受詞 | `calculate_target_shares()` | `calc()` |
| 魔法數字取成常數；跨模組共用的放 `config/settings.py` | `OVERBOUGHT_PERCENTILE = 0.9` | `quantile(0.9)` |
| 新函數要有 type hints 和 docstring（寫 Args／Returns） | `def f(df: pd.DataFrame) -> pd.Series:` | `def f(d):` |

## 2. 計算公式要能逐行驗證

每個中間步驟取一個有意義的名字，讓量化分析師不必讀程式也能對照公式。

```python
# ❌ 一行塞完，無法驗證
rsv = 100 * (c - l.rolling(9).min()) / (h.rolling(9).max() - l.rolling(9).min())

# ✅ 一步一個名字；註解寫數學含義
lowest_low_9d = low_series.rolling(window=9).min()
highest_high_9d = high_series.rolling(window=9).max()
raw_stochastic = 100 * (close - lowest_low_9d) / (highest_high_9d - lowest_low_9d)  # RSV
k_line = raw_stochastic.ewm(com=2).mean()
```

新公式要有「已知輸入 → 手算預期值」的測試（見 `CLAUDE.md`「測試與驗證」）。

## 3. 註解

**原則**：寫**為什麼**，不寫做什麼；寫限制與數字來源；程式改了仍要成立。

| 放哪 | 回答什麼 | 給誰 |
|---|---|---|
| 函數 docstring | 輸入、輸出、前提（契約） | 呼叫者 |
| 行內註解 | 反直覺的「為什麼」 | 維護者 |
| commit／ADR／issue | 當初怎麼發現、改了什麼 | 考古者 |

```python
# ❌ 寫做什麼
ma_short = df['Close'].rolling(20).mean()  # 計算 20 天均線
# ❌ 寫修正史（屬於 commit／issue）
# 【2026-09-26 修正】連跑 9 天發現現金爆到 60%，根因是……
# ✅ 寫為什麼與來源
ma_short = df['Close'].rolling(20).mean()  # 20 日線反應短期動量，用於入場確認
```

需要保留背景時，留一句結論＋編號就好，例：`# SELL 釋出的資金第一輪就重分配，否則現金會超標（#<issue 編號>）`。

## 4. 模組開頭註解（≤10 行）

```python
"""
<一句話職責>。

不做什麼：<邊界，例：只回報分數，不直接改權重>
上游：<誰呼叫、讀哪些 state 欄位>
下游：<輸出給誰、寫哪些檔>
不變量：<永遠成立的事，例：權重總和 ≤ 1 − 最低現金>
"""
```

好範例：`utils/runtime/run_events.py`（開頭直接列出嚴重度定義）。設計理由寫在 ADR，開頭只放連結。

## 5. 尺寸與拆法

| | 上限 | 拆的訊號 | 怎麼拆 |
|---|---|---|---|
| 函數 | **≤50 行**，理想 20–30 行 | 要捲動才看得完；巢狀 ≥3 層 | 每一步抽成具名函數；用提早 return 攤平巢狀 |
| 參數 | ≤6 個 | 同一組參數到處一起傳 | 打包成 dataclass／TypedDict |
| 模組 | **300–500 行警戒** | 一句話說不出職責 | 依**變更理由**拆，不是依行數平均切 |

研究或回測腳本放 `research/`，不跟正式流程（`agents/`、`utils/`）混在一起。

## 6. 架構

| 檢核 | 本專案的具體規則 |
|---|---|
| 依賴**單向** | 進入點 → `agents/` → `utils/` → `config/`；下層不 import 上層，共用函數往下移 |
| 一件事只在一處 | 規則只寫在一個函數裡，參數只放 `config/settings.py` |
| 能單獨測試 | 計算寫成純函數；檔案、網路、LLM 用注入，測試才能 stub |
| 文件跟程式一致 | 架構變了就同步 `docs/architecture.md`；重大決定寫 ADR |

## 7. 錯誤處理

| 規則 | 做法 |
|---|---|
| **不吞錯** | `except` 要留下原因（錯誤清單或事件），不能只 `return {}` 或 `continue` |
| 分清「沒資料」和「抓失敗」 | 回傳值要讓呼叫端分得出來，例：`None` 加錯誤訊息，不是空 dict |
| 只在邊界接錯 | 網路、檔案、LLM 呼叫的地方才接；內部計算出錯就直接拋出 |
| 降級要告警 | 退回模板或中性值時，寫一筆 `warn` 事件 |
| 寬泛 except 要說明 | `except Exception:  # noqa: BLE001 - <為什麼可以接住全部>` |

## 8. Log

| 用途 | 寫到哪 |
|---|---|
| 要人注意的事 | `RunEventLog` → `logs/events/{日期}.jsonl`；嚴重度用 `utils/runtime/run_events.py` 的 info／warn／error／fatal |
| 每日流程紀錄 | `PipelineLogger` → `logs/daily_log_{日期}.json` |
| 終端機進度 | `print` 只能用在進入點（`main.py`、`settle.py`）；`agents/`、`utils/` 不用 |

寫訊息的方式：一事件一筆，寫「發生什麼＋要做什麼」，帶股票代號、日期。

## 9. 審查清單

**可讀性**
- [ ] 名字不縮寫，看名字就懂意圖？魔法數字有命名？
- [ ] 公式能逐行對照數學？新函數有 type hints？
- [ ] 註解寫為什麼，沒有寫修正史？

**結構**
- [ ] 函數 ≤50 行、巢狀 <3 層、參數 ≤6 個？
- [ ] 沒有下層 import 上層？規則與參數只在一處？
- [ ] 錯誤有留原因？降級有寫 `warn` 事件？

**狀態與上下游**（見 `CLAUDE.md`「工作原則」）
- [ ] 條件連續多天成立時，會不會每天重複觸發？
- [ ] 上下游會不會讀或改同一個部位？
- [ ] 改買賣／配置時，有「連跑多天」或「跨模組」測試？

## 10. 讓 AI 重構的流程

1. **先寫測試鎖住現有輸出**，抓出「不小心改到行為」。
2. **一模組一 commit**；重構和改行為分成不同 commit。
3. **每步都驗證**：`pytest` 全過。動到買賣／配置路徑時，由使用者下 `/strategy-replay`，結果要零差異。
4. diff 大到看不完，就再切小。

---

參考：Robert C. Martin《Clean Code》；pandas 官方文件。
