# ADR 0012: 跨天記憶集中成單一記憶庫：三層、單一寫入者、依成交落定

日期：2026-10-18　｜　證據：#26（設計討論）、#25／#27 回放分析；`utils/reentry_cooldown.py`、`utils/single_stock_overage.py`、`utils/active_share_streak.py`、`utils/macro_risk_signals.py`、`utils/portfolio_writer.py` 模組說明

## Status (狀態)
Accepted（2026-10-18 使用者確認；ADR-0007「自己保留的欄位」中的倉位標籤部分由本 ADR 取代）

## Context (背景/脈絡)
2026-09-28～10-18 同一類 bug 修了 6 次：**條件連續多天成立，每天從零重算，被當成新事件重複觸發**（超買每天賣、死叉每天砍、停損 2303 連砍三次等）。每次只在症狀所在的模組加一份記憶，結果記憶散在 6 處：持股清單的 `position_tag`／`breakout_seen`、4 個各自的 JSON 追蹤檔，加上完全沒有記憶的 Allocator（33 筆非信號減碼、成本 261 萬，#27）。各處自己存、自己讀，上下游看不到彼此；寫入時機也不一致——倉位標籤已依成交校正，冷卻期卻在 `main.py` 依「決定」就寫死。

## Decision (決策/方案)
1. **單一檔案** `memory_store.json`（放 `_DATA_DIR_ACTIVE`，練習／正式自動隔離，同 ADR-0008），由 `utils/memory_store.py` 統一讀寫。分三層：

   | 層 | 欄位 | 寫（提案） | 讀 | 重置 |
   |---|---|---|---|---|
   | 個股 | `position_tag`、`breakout_seen` | Strategist | Strategist | 新進場 → `Full`／`false`；全賣 → 刪除 |
   | 個股 | `sold_out_on`（冷卻期） | Strategist | Strategist | 超過 `REENTRY_COOLDOWN_TRADING_DAYS` 刪除 |
   | 個股 | `over_limit_since`（單股超限） | Compliance | Compliance | 回到上限內或當日違規 → 刪除 |
   | 投組 | `active_share_streak` | `main.py`（Compliance 結果） | `main.py`、報告書 §9 | PASS 歸零 |
   | 投組 | `last_target_weights` | Allocator | **本 ADR 不讀**（#27 用） | 每天整份覆寫 |
   | 市場 | `semiconductor_risk_off` | `main.py`（SOX 訊號） | Selector、Allocator、D-Plan | 撐過 `SOX_RISK_OFF_MIN_HOLD_DAYS` 才解除 |

2. **單一寫入者**：每個欄位只有表中一個寫入者；其他模組只讀。
3. **先寫提案、settle 落定**：圖內只用 `PipelineState.memory` 傳遞；`main.py` 跑完把「記憶提案」存進當天的計畫紀錄（`plan_record`），**不直接寫** `memory_store.json`。`settle.py` 依實際成交落定後才寫入，並把當天版本另存一份歷史檔供回放。
   - 個股層：未成交的股票沿用前一天的記憶（`position_tag` 現行做法，擴及冷卻期）。
   - 投組、市場層：與成交無關，提案原樣落定。
4. **開賽隔離**：日期早於開賽日的 `over_limit_since`、`active_share_streak` 讀取時丟棄（沿用現行規則）。
5. **不用 LangGraph Store／Checkpointer**：已裝的 `langgraph 1.2.11` 只有記憶體版 Store，存硬碟要另裝套件；Checkpointer 存二進位快照，人無法直接核對；`settle.py` 也不在圖裡。介面仿 Store（讀／提案／落定），日後要換可替換。
6. **不搬** `warning_log.json`（官方警告次數，另一套機制）。

## 不變量（每條配一個多日或跨模組測試）
| # | 不變量 | 測試 |
|---|---|---|
| M1 | 同一條件連續 N 天成立，只觸發一次（停損減碼、超買減碼、死叉） | 連跑 5 天同一指標 |
| M2 | 沒成交的股票，個股記憶與前一天相同 | settle 標記未成交 → 比對前後 |
| M3 | 每個欄位只有一個寫入者 | 各節點輸出只改自己的欄位 |
| M4 | 同一天重跑 `main.py` 兩次，結果相同 | 跑兩次比對提案 |
| M5 | 全賣後個股記憶只留 `sold_out_on`；新進場從 `Full`／`false` 開始 | 賣光→買回 跨 3 天 |
| M6 | 開賽前的紀錄不影響正賽 | 練習期最後一天 FAIL → 正賽首日 |
| M7 | 存檔再讀回內容不變；搬遷前後回放逐筆一致 | 讀寫往返＋`/strategy-replay` |

## Consequences (後果/影響)
- 好處：上下游讀同一份記憶；新增記憶只要在表中加一列並指定寫入者；回放可用當天真實的記憶當起點（現在冷卻期、超限追蹤的回放起點一律空白）。
- 代價：要搬 4 個追蹤檔與持股清單的兩個欄位，`settle.py`、`strategy_replay.py`、dashboard 讀取路徑都要改；需一次性搬遷腳本把現有檔案轉進新格式。
- 唯一的行為差異：冷卻期改成「全賣**有成交**才開始」。目前 `REENTRY_COOLDOWN_TRADING_DAYS = 0`（不冷卻），練習期回放應逐筆一致。
- 限制：`settle.py` 沒跑（例如資料包缺漏），記憶就停在前一天；下一次 `main.py` 讀到舊版本，要在事件檔（ADR-0011）報警。
