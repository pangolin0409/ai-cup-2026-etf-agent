# 大跌日候補池擴到官方 150 檔 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Stage2 候補用完、選股仍不足 20 檔時，從官方 150 檔挑「沒大跌、多頭排列」的股票續補，讓 11/06 D-Plan 能過檔數下限。

**Architecture:** Selector 在 `backfill_from_stage2_ranking` 之後多一層 `backfill_from_official_universe`；只在仍不足 `SELECTOR_TARGET_MIN` 時觸發，平常日行為不變。行情節點改抓整份官方名單，續補股才有指標可判斷。續補股進 `selected_stocks`，下游（Strategist 給信號、Allocator 依 ADR-0013 為 `stock_count_min` 讓步）沿用既有機制。

**Tech Stack:** Python 3（conda `profolio`）、pytest、既有 `MarketDataLoader`。

**Spec:** 本對話 2026-11-05 的根因調查（見文末「根因證據」）；使用者選定選項 1（擴大候補池）。

## Global Constraints

- Python：`/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。
- 測試不碰外部：不呼叫 Gemini、不連網、不寫 `data/`；用 `make_indicators()`、`tmp_path`。
- 函數 ≤50 行；`agents/` 不用 `print`。
- 註解寫「為什麼」，不寫修正史。
- 只改本次碰到的地方；`selector.py` 已 400 行，新增後若超過 500 行要提出拆分。
- commit 訊息附 issue 編號；**使用者確認後才 commit、才上線**。
- 截止：11/06 08:55 前上傳 D-Plan。

## 待使用者確認的決定（開工前）

| # | 決定 | 計畫預設 |
|---|---|---|
| D1 | 續補篩選規則 | **A：過安全閥＋`close > MA20 > MA60`**，依 `calculate_selection_score` 由高到低 |
| D2 | 記在哪張 issue | 開新 bug issue（或記在 #40 留言） |

## Review Focus

1. **候補池外的股票沒有產業別**：`risk_checker`、`meta_agent` 從 `candidate_pool` 查產業，續補股會落到「未分類」。預期：不因此誤報產業集中。→ Task 4 檢查 11/06 重跑的 `risk_checker` 輸出。
2. **續補股被 Strategist 判 HOLD**：`hold_no_add` 上限 0，靠 `relaxable_for: stock_count_min` 讓步才買得到。預期：Allocator 讓步後 ≥20 檔。→ Task 4 重跑驗證（今晚的 `5876`、`2886` 就是因為整體無解才沒被讓步買進）。
3. **平常日不能多抓、多補**：Stage2 補得滿時，續補函數不能被呼叫。→ Task 1 測試 `test_sel17`。
4. **續補股不能是今天被安全閥排除、或已在名單內的**。→ Task 1 測試 `test_sel16`。
5. **行情多抓約 100 檔，抓取時間變長**。預期：`main.py` 仍在 12 分鐘內。→ Task 4 記錄執行時間。

---

### Task 1: 官方名單續補函數

**Files:**
- Modify: `agents/selector.py`（`backfill_from_stage2_ranking` 之後新增函數）
- Test: `test/test_selector.py`（接在 SEL-15 後，編 SEL-16～18）

**Interfaces:**
- Produces: `backfill_from_official_universe(selected: list[str], universe_codes: list[str], unavailable_codes: set[str], market_data: dict, target_min: int) -> dict`，回傳 `{"selected": [...], "backfilled": [...]}`，格式同 `backfill_from_stage2_ranking`。

- [ ] **Step 1: 寫失敗測試**

```python
# SEL-16: ★ 大跌日 Stage2 用完仍不足：從官方名單挑過安全閥＋多頭排列的，依動能分數高到低補
def test_sel16_universe_backfill_picks_bullish_by_score():
    market_data = {
        "U1": make_indicators(close=110, ma20=105, ma60=100, k=60, d=50),   # 多頭、分數高
        "U2": make_indicators(close=103, ma20=102, ma60=100, k=50, d=50),   # 多頭、分數低
        "U3": make_indicators(close=95, ma20=100, ma60=105, k=50, d=50),    # 空頭排列 → 不補
        "U4": make_indicators(close=110, ma20=105, ma60=100, k=60, d=50, recent_3day_change_pct=-0.06),  # 安全閥
        "X1": make_indicators(close=110, ma20=105, ma60=100, k=60, d=50),   # 今天已被排除
    }
    result = backfill_from_official_universe(
        ["S1"], ["S1", "U1", "U2", "U3", "U4", "X1", "NODATA"], {"X1"}, market_data, target_min=3
    )
    assert result["selected"] == ["S1", "U1", "U2"]
    assert result["backfilled"] == ["U1", "U2"]

# SEL-17: 已達下限就不補
def test_sel17_universe_backfill_noop_when_target_met():
    md = {"U1": make_indicators(close=110, ma20=105, ma60=100, k=60, d=50)}
    result = backfill_from_official_universe(["S1", "S2"], ["U1"], set(), md, target_min=2)
    assert result == {"selected": ["S1", "S2"], "backfilled": []}

# SEL-18: 名單內合格股不夠時，補多少算多少，不報錯
def test_sel18_universe_backfill_partial_when_pool_short():
    md = {"U1": make_indicators(close=110, ma20=105, ma60=100, k=60, d=50)}
    result = backfill_from_official_universe(["S1"], ["U1"], set(), md, target_min=5)
    assert result["selected"] == ["S1", "U1"]
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest test/test_selector.py -k "sel16 or sel17 or sel18" -v`
Expected: FAIL（ImportError：`backfill_from_official_universe`）

- [ ] **Step 3: 實作 `backfill_from_official_universe`**

跳過 `selected`、`unavailable_codes`、沒行情的；合格＝`is_excluded_by_avoidance_rules` 沒擋，而且 `close > MA20 > MA60`；依 `calculate_selection_score(MA20, MA60, K, D)` 由高到低補到 `target_min`。docstring 寫為什麼：Stage2 只有約 48 檔，全面大跌時會被安全閥清空；多頭排列是為了不買正在走弱的股票。

- [ ] **Step 4: 跑測試確認通過**

Run: `python3 -m pytest test/test_selector.py -v`
Expected: 全 PASS

---

### Task 2: Selector 串接續補＋行情改抓整份官方名單

**Files:**
- Modify: `agents/selector.py`（`SelectorAgent.run`、`_build_stock_reason`、`_build_selection_summary`）
- Modify: `orchestrator.py:49-51`（`load_market_data_node` 的 `all_codes`）
- Test: `test/test_selector.py`（SEL-19）、`test/test_integration.py`（若既有測試斷言抓取代碼清單，同步更新）

**Interfaces:**
- Consumes: Task 1 的 `backfill_from_official_universe`；`utils.data.official_universe.load_official_stock_universe() -> dict[str, dict]`。
- Produces: `selected_stocks` 可能含 Layer3／Stage2 以外的代碼；其 `stock_details[code]["reason"]` 以 `【本日官方名單遞補】` 開頭。

- [ ] **Step 1: 寫失敗測試**

```python
# SEL-19: ★ Agent 串接：Layer3＋Stage2 全被安全閥擋，從官方名單補足 target_min，理由標「官方名單遞補」
def test_sel19_agent_backfills_from_official_universe(tmp_path, monkeypatch):
    target_min = settings.SELECTOR_TARGET_MIN
    crashed = [f"C{i}" for i in range(target_min)]
    _write_layer3_fixture(tmp_path, monkeypatch, selected_codes=crashed, stage2_codes=crashed)
    universe = [f"U{i}" for i in range(target_min)]
    monkeypatch.setattr("agents.selector.load_official_stock_universe",
                        lambda: {c: {"name": c, "market_type": "上市", "sector": ""} for c in crashed + universe})
    md = {c: make_indicators(close=100, ma20=100, ma60=100, k=50, d=50) for c in crashed}
    for c in crashed:
        md[c]["recent_3day_change_pct"] = -0.08
    md.update({c: make_indicators(close=110, ma20=105, ma60=100, k=60, d=50) for c in universe})
    result = SelectorAgent().run({"market_data": md, "decision_sources": {}})
    assert len(result["selected_stocks"]) == target_min
    assert not set(result["selected_stocks"]) & set(crashed)
    assert result["stock_details"]["U0"]["reason"].startswith("【本日官方名單遞補】")
```

- [ ] **Step 2: 跑測試確認失敗**

Run: `python3 -m pytest test/test_selector.py::test_sel19_agent_backfills_from_official_universe -v`
Expected: FAIL（只有 0 檔或 AttributeError）

- [ ] **Step 3: 串接**
  - `SelectorAgent.run`：Stage2 續補後若仍 `< SELECTOR_TARGET_MIN`，呼叫 `backfill_from_official_universe(selected, sorted(load_official_stock_universe()), set(daily_excluded), market_data, SELECTOR_TARGET_MIN)`；放在半導體換股**之前**。
  - `_build_stock_reason` 多收 `universe_backfilled_codes: set[str]`，命中時回 `【本日官方名單遞補】過當日安全閥且多頭排列，Stage2 候補已用完`。
  - `_build_selection_summary` 列出官方名單遞補的代碼。
  - `orchestrator.load_market_data_node`：`all_codes` 併入 `load_official_stock_universe()` 的全部代碼。

- [ ] **Step 4: 跑整套測試**

Run: `python3 -m pytest`
Expected: 全 PASS（基準 672 passed ＋ 新增 4 條）

---

### Task 3: 用今晚真實行情離線驗證（不寫檔）

**Files:** 只用 scratchpad 腳本，不改 repo。

- [ ] **Step 1:** 讀 scratchpad 的 `md150_1106.json`（今晚已抓的 148 檔行情）＋ `logs/daily_log_2026-11-06.json` 的 state，單獨跑 `SelectorAgent().run`。
  Expected：`selected_stocks` = 20 檔；遞補代碼來自 `2880`、`5880`、`2892`、`2207`、`2884` 等多頭排列股；沒有任何今天被安全閥排除的代碼。
- [ ] **Step 2:** 把結果整理成「改前 14 檔 vs 改後 20 檔」表給使用者看。

---

### Task 4: 回放、上線、重跑 11/06 D-Plan

- [ ] **Step 1: 使用者下 `/strategy-replay`**
  Expected：過去各日改前改後**完全相同**（日誌只有候選池行情、平常日 Stage2 補得滿，續補不會觸發）。這條證明平常日沒副作用；大跌日效果看 Task 3。
- [ ] **Step 2: 使用者確認後 commit**

```bash
git add agents/selector.py orchestrator.py test/test_selector.py test/test_integration.py docs/superpowers/plans/2026-11-05-selector-universe-backfill.md
git commit -m "大跌日候補池擴到官方 150 檔 (#<issue>)"
```

- [ ] **Step 3: 重跑**
  Run（背景）：`python3 main.py --mode formal --date 2026-11-06`
  Expected：`DPLAN_WRITTEN` 出現；`FINAL_DECISION` 預估持股 ≥20；沒有 `fatal`、`DPLAN_VALIDATION_FAILED`。
- [ ] **Step 4: 讀事件檔判定**（照 `/daily-run` 第 5 步）；確認 Review Focus 1、2、5。
- [ ] **Step 5: issue 留言**：根因、測試數、11/06 重跑結果；等使用者確認才關。

---

## 根因證據（2026-11-05 晚實測）

| 層級 | 檔數 | 今天過安全閥 |
|---|---|---|
| Layer3 名單 | 28 | 14 |
| Stage2 排序 | 48 | 15（含要賣的 `2330`） |
| 官方名單 | 148 | 37（Stage2 外 23 檔） |

- 持股 20 檔，停損／趨勢反轉全賣 3 檔 → 17；可新買只剩 `5876`、`2886` → 最多 19，求解器判無解。
- 不交 11/06：記警告（官方累計變 2/3）、繳交只剩 1 天可漏。
