---
name: weekly-selection
description: 每週選股作業程序：週五收盤後、/daily-run 之前，依序跑 Layer1→Layer2→抓法說會→Layer3，檢查各層結果並比對上週名單。新名單從當晚寫的 D-Plan（下週一交易）生效。用法：/weekly-selection。
disable-model-invocation: true
---

# /weekly-selection：每週選股（Layer1→2→3）

**每週五收盤後、跑 `/daily-run` 之前執行；新名單從當晚寫的 D-Plan（下週一交易）生效。**

這個 skill 會覆蓋正式選股結果與 `data/candidate_pool.json`，只在使用者輸入 `/weekly-selection` 時執行。**不改選股邏輯與門檻、不 commit**。背景見 #20、`docs/context/stock_selection.md`。

Python 一律用 `/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3`，在 repo 根目錄執行。下面用 `$PY` 代表這個路徑、`$OUT` 代表 `stock_selection/output`、`$RUN` 代表今天日期（`YYYY-MM-DD`）。

## 何時使用

| 情況 | 用不用 |
|---|---|
| 週五晚、開賽前首次選股 | ✅ |
| 週五休市 | ✅ 改在本週最後一個交易日晚上跑 |
| 練習模式 | ❌ 練習固定用 9/21 名單（`PRACTICE_SELECTION_AS_OF`），跑了也不會用到 |
| 想測試改過的選股邏輯 | ❌ 不在本 skill 範圍 |

## 1. 前置檢查（唯讀）

| 檢查 | 怎麼看 | 不通過時 |
|---|---|---|
| 今天是交易日 | `utils.runtime.trading_calendar.is_trading_day` | 停下來問使用者 |
| 今晚還沒跑 `/daily-run` | `data/current_portfolio.json` 的 `date` 不是今天 | 提醒：今晚 D-Plan 已寫，新名單要下次才生效；問要不要繼續 |
| 有 `GOOGLE_API_KEY` | `.env` 有這個 key（不要印出值） | 停下來；沒 key 的 Layer3 全走 fallback，等於沒有 AI 判斷 |
| 上次選股日期 | `$OUT/layer3_final_selection.json` 的修改時間 | 只告知使用者 |

先跟使用者講一句：上次選股是哪天、這次預計約 25 分鐘、會呼叫 Gemini 約 80 次（10/16 實跑：24 分鐘、83 次）。

## 2. 封存上週結果

`output/` 不進 git、每次重跑都會覆蓋，不封存就沒有上週名單可比對。

```bash
PREV=$(date -r $OUT/layer3_final_selection.json +%F)   # 上次選股日期
mkdir -p $OUT/history/$PREV/raw_cache
cp $OUT/*.csv $OUT/*.json $OUT/*.log data/candidate_pool.json $OUT/history/$PREV/
```

再把**會過期的快取**搬進同一個封存資料夾，強制重抓最新資料：

| 搬走（每次重抓） | 保留（帶日期或期別，回測用） |
|---|---|
| `daily_history_*`、`price_history_ext_*` | `*_as_of_*` |
| `fundamentals_*`、`eps_history_*`、`shares_outstanding_*` | `institutional_flow_tpex_<日期>` |
| `monthly_revenue`、`margin_balance`、`institutional_flow_twse.json` | `mops_revenue_*` |

```bash
cd $OUT/raw_cache && mv daily_history_* price_history_ext_* fundamentals_* eps_history_* \
  shares_outstanding_* monthly_revenue.json margin_balance.json institutional_flow_twse.json \
  ../history/$PREV/raw_cache/
```

Why：`data_sources.py` 的快取沒有過期機制，沒搬走的話 Layer1／2 會用上週行情，結果跟上週一模一樣。

## 3. Layer1：基本面

```bash
$PY stock_selection/run_layer1.py 2>&1 | tee $OUT/run_layer1.log
```

- 用 `run_in_background` 執行，約數分鐘；等完成通知，不要一直讀輸出。
- 檢查：
  - 處理檔數接近 150；「跳過」超過 10 檔要回報（多半是網路或資料源問題）。
  - 確認行情是今天的：快取沒有日期欄位，改用 yfinance 查 `2330.TW` 最後一個交易日，再比對 `raw_cache/daily_history_2330.json` 最後一筆收盤價相同。
  - 通過檔數跟上週（`history/$PREV/layer1_result.csv`）差超過 ±20 檔要回報。

## 4. Layer2：三因子打分

```bash
$PY stock_selection/run_layer2.py 2>&1 | tee $OUT/run_layer2.log
```

- 檢查：
  - 印出的「當月營收期別」是最新已公布的月份（每月 10 日前公布上月）。
  - `layer2_candidates.csv` 剛好 40 檔。
  - 全部股票的法人籌碼分數都是 0 或缺值：資料源異常，停下來回報。

## 5. 更新法說會

用**這次**的前 40 名抓，不是預設的舊候選池（`data/candidate_pool.json` 還是上週的）：

```bash
CODES=$($PY -c "import csv; print(' '.join(r['code'] for r in csv.DictReader(open('$OUT/layer2_candidates.csv', encoding='utf-8-sig'))))")
$PY stock_selection/fetch_earnings_calls.py --codes $CODES
```

- 回報最後一行統計：存檔、沒有文章、太舊、失敗各幾檔。
- 「失敗」不為 0 時列出代號，問使用者要不要重抓；沒有文章或太舊是正常的，Layer3 會註明查無資料。
- 已有的檔案會被重寫，常常只差第二行的抓取時間：用 `git diff --stat -- stock_selection/法說文本/` 找出只改 1 行的檔，`git checkout` 還原，只留真正新增或改內容的檔。
- 回報有沒有**新的法說會**（檔名日期比上次新），不是只看新增檔數——新進候選股的舊文章也會算成新增。

## 6. Layer3：AI 判斷＋裁切

```bash
TEST_MODE=false $PY stock_selection/run_layer3.py 2>&1 | tee $OUT/run_layer3.log
```

- **一定要明確帶 `TEST_MODE=false`**：`TEST_MODE=true` 時候選池路徑指向練習用的 9/21 檔，會被覆蓋。
- 用 `run_in_background` 執行。
- 檢查：
  - Stage1 來源統計：`fallback_*` 超過 5 檔要回報（Gemini 失敗或逾時）。
  - Stage2 來源是 `llm`；是 `fallback_*` 代表只用 Layer2 原始排名，要回報。
  - 最終檔數在 20–30。

## 7. 比對上週名單

```bash
$PY - <<EOF
import json
before = set(json.load(open("$OUT/history/$PREV/layer3_final_selection.json"))["selected_codes"])
after = set(json.load(open("$OUT/layer3_final_selection.json"))["selected_codes"])
print(f"上週 {len(before)} 檔 → 本週 {len(after)} 檔，留任 {len(before & after)}")
print("新進：", sorted(after - before))
print("移出：", sorted(before - after))
EOF
```

新進、移出要附股票名稱（查 `official_doc/stock_150_list.csv`）。

完成後把本週結果也存一份：`mkdir -p $OUT/history/$RUN && cp $OUT/*.csv $OUT/*.json $OUT/*.log data/candidate_pool.json $OUT/history/$RUN/`。

## 8. 回報

照 CLAUDE.md「回報法度」：

1. **第一句就是結論**：本週幾檔、換了幾檔、有沒有異常。
2. 各層檢查表：L1 通過、L2 前 40、法說會、L3 來源、最終檔數，每列標 ✅／⚠️。
3. 新進／移出名單表（代號、名稱、產業）。
4. 換手超過 10 檔要特別提醒：週一可能要賣十幾檔，交易成本與 D-Plan 30 筆上限要注意。

最後提醒使用者：**接著跑 `/daily-run`**，今晚的 D-Plan 就會用新名單。

## 中途失敗

- 任何一層 exit 不是 0：停下來回報錯誤，不要自己改程式重跑。
- 要退回上週名單：把 `history/$PREV/` 的 `layer*`、`candidate_pool.json` 複製回原位即可（`candidate_pool.json` 放回 `data/`）。
