# 台股主動式 ETF Agent（AI CUP 2026 TEAM_11009）

AI CUP 2026「Agent 基金經理人」參賽系統：以 10 億元虛擬本金在台股全市場選股，每天交易日前繳交決策報告（D-Plan）。
買賣、權重、股數全部由程式規則算出；LLM（Gemini）只寫說明文字，失敗時退回模板，不影響交易。

## 先讀這些

| 想知道 | 看哪裡 |
|---|---|
| 比賽目的、限制、策略定位、目前問題 | [CONTEXT.md](CONTEXT.md) 與 [docs/context/](docs/context/) |
| 系統架構、各模組職責、D-Plan 每段從哪來 | [docs/architecture.md](docs/architecture.md) |
| 為什麼這樣設計 | [docs/adr/](docs/adr/) |
| 待辦 | GitHub Issues（規則見 [docs/issue_rules.md](docs/issue_rules.md)） |

## 環境

```bash
# conda 環境 profolio（Python 3.10）
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pip install -r requirements.txt
cp .env.example .env   # 填 GOOGLE_API_KEY、TEAM_ID 等
```

## 每天怎麼跑

每天晚上先結算今天（T），再寫明天（T+1）的 D-Plan（[ADR-0006](docs/adr/0006-split-dplan-and-settlement.md)）。

```bash
PY=/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3

# 後台「文件繳交」頁下載主辦方資料包（約 19:00 後產生），放進 reports/<結算日>/
# 正式
$PY settle.py --mode formal --date 2026-10-27
$PY main.py --mode formal --date 2026-10-28

# 測試帳戶：資料寫到 data/test、logs/test、reports/test
$PY settle.py --mode test --date 2026-10-22
$PY main.py --mode test --date 2026-10-23

# 唯讀儀表板（持股、淨值、產業分布、當日 D-Plan、合規追蹤）
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/streamlit run dashboard/app.py
```

主要產出（`reports/{作業日}/`，作業日＝D-Plan 交易日的前一交易日，資料包也放這）：`D-Plan_{team_id}_{date}.json`（每日繳交物，通過官方 schema v4.3 才寫出）、`decision_report_{date}.txt`、`logs/daily_log_{date}.json`、`data/plan_records/plan_{date}.json`（給 `settle.py` 結算用）。

## 測試

```bash
/Users/gordonfang/opt/anaconda3/envs/profolio/bin/python3 -m pytest
```
