"""
系統設定與規則常數

所有魔法數字（配置上限、風險門檻、迴圈次數上限等）都集中在這裡命名，
包含競賽硬性規則（合規規則，見 docs/context/competition_rules.md）。
修改競賽規則時，只需要改這個檔案，不用動 agents 裡的邏輯程式碼。
"""

import os
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parent.parent
load_dotenv(PROJECT_ROOT / ".env")


# ---------------------------------------------------------------------------
# API 與環境設定
# ---------------------------------------------------------------------------
GOOGLE_API_KEY = os.getenv("GOOGLE_API_KEY", "")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.6-flash")
# 依任務分級（使用者 2026-10-22 決定；價格與實測見 docs/context/tech_stack_and_data.md §2）：
# - 只是改寫句子（Layer3 白話改寫、Meta 報告書敘述）→ 便宜的 lite
# - 選股判斷（Layer3 Stage1／Stage2）→ 較新的旗艦；一週只跑一次，成本小、選錯股代價大
# - 其餘（Strategist、D-Plan 寫手與審查員）→ 主模型
GEMINI_LITE_MODEL = os.getenv("GEMINI_LITE_MODEL", "gemini-3.5-flash-lite")
GEMINI_SELECTION_MODEL = os.getenv("GEMINI_SELECTION_MODEL", "gemini-4-argon")
# D-Plan 審查員要挑出文字跟事實不符的地方，不是改寫；實測 lite 判得比主模型嚴、退件多，維持主模型
GEMINI_JUDGE_MODEL = os.getenv("GEMINI_JUDGE_MODEL", GEMINI_MODEL)

# Vertex AI 認證（優先於上面的 GOOGLE_API_KEY，見 utils/llm/gemini_client.py
# GeminiClient._get_client() 的判斷順序：GCP_PROJECT_ID + JSON_KEY_PATH
# 兩個都有設定就走 Vertex AI service account 認證，否則退回 API key 模式）。
GCP_PROJECT_ID = os.getenv("GCP_PROJECT_ID", "")
_json_key_path_raw = os.getenv("JSON_KEY_PATH", "")
# .env 裡通常是相對路徑（例如 "./xxx.json"），這裡一律轉成絕對路徑，
# 不管程式實際執行時的工作目錄是哪裡（例如從 stock_selection/ 底下執行）
# 都能正確找到金鑰檔。
JSON_KEY_PATH = str((PROJECT_ROOT / _json_key_path_raw).resolve()) if _json_key_path_raw else ""
GCP_LOCATION = os.getenv("GCP_LOCATION", "global")  # 實測 us-central1 對 gemini-3.8-flash 回傳404，global 才找得到模型

# 是否允許 Strategist / Meta Agent 呼叫 Gemini 產生自然語言敘述。
# 沒有設定 GOOGLE_API_KEY，或呼叫失敗時，一律自動退回樣板文字（deterministic fallback），
# 確保整條 pipeline 在沒有網路 / API key 的情況下依然能跑完並產生正確的數字結果。
ENABLE_LLM_NARRATIVE = os.getenv("ENABLE_LLM_NARRATIVE", "true").lower() == "true"


# ---------------------------------------------------------------------------
# 競賽配置
# ---------------------------------------------------------------------------
COMPETITION_START = os.getenv("COMPETITION_START", "2026-10-27")  # 10/26 是光復節補假休市，第一個交易日是 10/27
COMPETITION_END = os.getenv("COMPETITION_END", "2026-11-27")
INITIAL_CAPITAL = float(os.getenv("INITIAL_CAPITAL", "1000000000"))  # 比賽實際起始資金：新台幣 10 億元

# 比賽辦法第四節第(三)點：24個交易日中至少22日(含)成功繳交才列入排名，固定數字（不是用
# 「總交易日-2」推算），即使我方休市日清單漏列了幾天導致算出的總交易日不是24，這個22的
# 門檻也不會跟著變動——寧可用官方講死的數字，不要用可能算錯的推算值。
MIN_REQUIRED_SUBMISSION_DAYS = 22


# ---------------------------------------------------------------------------
# 資料路徑
# ---------------------------------------------------------------------------
DATA_DIR = PROJECT_ROOT / "data"
LOGS_DIR = PROJECT_ROOT / "logs"
REPORTS_DIR = PROJECT_ROOT / "reports"
PROMPTS_DIR = PROJECT_ROOT / "prompts"

# TEST_MODE=true 時，main.py 每次執行都會真的把交易回寫進 data/current_portfolio.json
# （見 utils/settle/portfolio_writer.py），沒有版控可以復原。要測任意日期（含比現有持倉
# 更早的日期）又不想動到真實持倉狀態時，開這個旗標，把「會被寫入/累積狀態」的
# 四個路徑（持倉、持倉歷史快照、日誌、報告書）整組換到 data/test、logs/test、
# reports/test 底下，彼此完全獨立，可以重複跑、跑任意日期都不影響真實資料。
# CANDIDATE_POOL_PATH 等「唯讀參考資料」故意不跟著換——那些是 stock_selection
# 算好的候選池，測試模式下也該讀到同一份，不需要另外複製一份。
#
# 2026-10-12：軌道二「乾淨雙軌」（run_dual_track.py、DUAL_TRACK_SUBDIR）退役，
# A 組 9/21–10/8 的資料搬進 data/test 當練習資料，之後的練習改用正式流程
# （TEST_MODE=true 跑 settle.py → main.py）；舊的 9/8–9/21 練習資料封存在
# data/test_archive_0921（logs、reports 同名）。B 組沒有資料，直接移除；
# 2026-10-19 連同 run_shadow_b.py 與 SHADOW_B_MODE 一併刪除（#18）。
# utils/rules/submission_tracker.py 故意不吃這裡的 REPORTS_DIR（見該檔案模組
# 說明），這些實驗性軌道都不會被誤判成官方繳交。
TEST_MODE = os.getenv("TEST_MODE", "false").lower() == "true"
_ACTIVE_SUBDIR = "test" if TEST_MODE else None
_DATA_DIR_ACTIVE = (DATA_DIR / _ACTIVE_SUBDIR) if _ACTIVE_SUBDIR else DATA_DIR
LOGS_DIR = (PROJECT_ROOT / "logs" / _ACTIVE_SUBDIR) if _ACTIVE_SUBDIR else LOGS_DIR
REPORTS_DIR = (PROJECT_ROOT / "reports" / _ACTIVE_SUBDIR) if _ACTIVE_SUBDIR else REPORTS_DIR
# 每晚作業的統一異常事件檔 events/{作業日}.jsonl，settle.py 與 main.py 共寫，/daily-run 只讀這裡（#21）
EVENTS_DIR = LOGS_DIR / "events"

HISTORICAL_RETURN_PATH = DATA_DIR / "historical_return.json"
CANDIDATE_POOL_PATH = DATA_DIR / "candidate_pool.json"
CURRENT_PORTFOLIO_PATH = _DATA_DIR_ACTIVE / "current_portfolio.json"
PORTFOLIO_HISTORY_DIR = _DATA_DIR_ACTIVE / "portfolio_history"  # 每日持倉快照存檔，供事後查核/回測用
DATAPACKS_DIR = _DATA_DIR_ACTIVE / "datapacks"  # 10/21 前的資料包存檔，只讀；之後存在 reports/{作業日}/（utils/data/datapack.py）
PLAN_RECORDS_DIR = _DATA_DIR_ACTIVE / "plan_records"  # main.py 寫 D-Plan 時留給 settle.py 結算用的計畫紀錄
ACTIVE_ETF_HOLDINGS_PATH = DATA_DIR / "active_etf_holdings.json"
ACTIVE_ETF_HOLDINGS_SOURCE_URL = "https://act-etf.fundmeow.com/data.json"  # S3 原始外部來源（公開不需認證）
ACTIVE_ETF_HOLDINGS_TOP_N = 15  # 見update_active_etf_holdings.py、agents/compliance_checker.py的Active Share比較範圍

# 跨天記憶庫（ADR-0012，#26）：倉位標籤、冷卻期、單股超限、Active Share 連續天數、
# 半導體 risk-off、昨天的目標權重，集中存一份，見 utils/settle/memory_store.py。跟著 TEST_MODE
# 換到 data/test/ 底下，練習期的記憶不會混進正賽。每次 settle 落定另存一份歷史檔給回放用。
MEMORY_STORE_PATH = _DATA_DIR_ACTIVE / "memory_store.json"
MEMORY_HISTORY_DIR = _DATA_DIR_ACTIVE / "memory_history"

# 單股超限5天寬限期（比賽辦法第六節第(十三)點註3）：股價波動（不是加碼）造成單股
# 持股比例超過10%/25%上限時，有5個交易日可以自行減碼，第6個交易日還超標才算違規。
SINGLE_STOCK_OVERAGE_GRACE_TRADING_DAYS = 5
# 違規（加碼造成、或寬限期滿5天到期）時，把目標權重砍到上限的80%，留安全邊際——
# 不是砍到剛好貼著上限，避免隔天股價再小漲一點又立刻回到超標邊緣。
SINGLE_STOCK_OVERAGE_TARGET_RATIO = 0.8

# 累積3次警告退賽（比賽辦法第六節第(十四)點，6項條件合記一組計次）。
WARNING_LOG_PATH = _DATA_DIR_ACTIVE / "warning_log.json"
MAX_WARNING_STRIKES = 3

# Active Share 是獨立的「連續2個交易日」退賽規則（比賽辦法第六節第(十三)點），
# 跟上面累積3次的6項條件是分開的兩套機制，門檻更嚴，沒有容錯空間。
ACTIVE_SHARE_MAX_CONSECUTIVE_FAIL_DAYS = 2

# stock_selection/ 是獨立的三層篩選子系統（run_layer1.py→run_layer2.py→
# run_layer3.py，約每週跑一次），這裡是新版 Selector（agents/selector.py）
# 讀取它輸出結果的路徑。run_layer3.py 執行完會順便把 candidate_pool.json
# 也重新產生一份（見 stock_selection/run_layer3.py 的 _write_candidate_pool()）。
STOCK_SELECTION_OUTPUT_DIR = PROJECT_ROOT / "stock_selection" / "output"
LAYER2_CANDIDATES_PATH = STOCK_SELECTION_OUTPUT_DIR / "layer2_candidates.csv"
LAYER3_FINAL_SELECTION_PATH = STOCK_SELECTION_OUTPUT_DIR / "layer3_final_selection.json"
LAYER3_STAGE1_RESULT_PATH = STOCK_SELECTION_OUTPUT_DIR / "layer3_stage1_result.json"
LAYER3_STAGE2_RESULT_PATH = STOCK_SELECTION_OUTPUT_DIR / "layer3_stage2_result.json"
# Layer3 研判的白話改寫（stock_selection/layer3_plain_summary.py），D-Plan 推論的「選股背景」用
LAYER3_PLAIN_SUMMARY_PATH = STOCK_SELECTION_OUTPUT_DIR / "layer3_plain_summary.json"
EARNINGS_CALL_TRANSCRIPTS_DIR = PROJECT_ROOT / "stock_selection" / "法說文本"
# Layer3 總經判斷依據的報告（D-Plan sources 用，fininst）
MACRO_OUTLOOK_REPORT_NAME = "玉山銀行 2026Q4 市場投資展望（玉山投資研究中心）"
MACRO_OUTLOOK_REPORT_URL = "https://www.esunbank.com/zh-tw/zh-tw/-/media/New-ESUNBANK/Marketing/epaper/report/20260921/20260921.pdf"
MACRO_OUTLOOK_REPORT_DATE = "2026-09-21"

# 練習模式暫時沿用 9/21 重建的選股（2026-10-12）：練習帳本（原雙軌 A 組）的持股是照
# 9/21 名單買的，跟正式 Layer3 名單只重疊一半；直接換成正式名單，第一天就要出清十幾檔、
# 決策超過 D-Plan 的 30 筆上限。名單、Stage1/Stage2、Layer2 分數、候選池五樣要一起換，
# 只換名單的話，9/21 的股票在正式的 Layer2 分數檔查不到，會被配 0%。
# 只在 TEST_MODE 生效；設成空字串（PRACTICE_SELECTION_AS_OF=）就改用正式名單練習。
PRACTICE_SELECTION_AS_OF = os.getenv("PRACTICE_SELECTION_AS_OF", "2026-09-21")
if TEST_MODE and PRACTICE_SELECTION_AS_OF:
    _practice_selection_dir = STOCK_SELECTION_OUTPUT_DIR / "dual_track"
    LAYER2_CANDIDATES_PATH = _practice_selection_dir / f"layer2_ranked_{PRACTICE_SELECTION_AS_OF}.csv"
    LAYER3_FINAL_SELECTION_PATH = _practice_selection_dir / f"layer3_final_selection_{PRACTICE_SELECTION_AS_OF}.json"
    LAYER3_STAGE1_RESULT_PATH = _practice_selection_dir / f"layer3_stage1_{PRACTICE_SELECTION_AS_OF}.json"
    LAYER3_STAGE2_RESULT_PATH = _practice_selection_dir / f"layer3_stage2_{PRACTICE_SELECTION_AS_OF}.json"
    CANDIDATE_POOL_PATH = _practice_selection_dir / f"candidate_pool_{PRACTICE_SELECTION_AS_OF}.json"
    LAYER3_PLAIN_SUMMARY_PATH = _practice_selection_dir / f"layer3_plain_summary_{PRACTICE_SELECTION_AS_OF}.json"

OFFICIAL_DOC_DIR = PROJECT_ROOT / "official_doc"
OFFICIAL_STOCK_LIST_PATH = OFFICIAL_DOC_DIR / "stock_150_list.csv"  # 主辦方公告的 150 檔可交易名單
DPLAN_SCHEMA_VERSION = "4.3"  # v4.3 schema 接受 4.x，照目前規格填 4.3
DPLAN_SCHEMA_PATH = OFFICIAL_DOC_DIR / "D-Plan.schema_v4.3.json"
# D-Plan sources 的 url 必須是絕對 URI；內部自產資料（回測結果）指向 repo 上的對應檔案，
# 配合 agent_metadata.code_version 對帳
PROJECT_REPO_BLOB_URL = "https://github.com/pangolin0409/ai-cup-2026-etf-agent/blob/main"


# ---------------------------------------------------------------------------
# 半導體 risk-off 防禦機制（2026-10-04定案，見對話中的驗證過程：
# utils/data/macro_risk_signals.py 的模組說明）
# ---------------------------------------------------------------------------
# 訊號本身用「近5天費半累積報酬」判斷，不是單日報酬——單日雜訊太重，實測
# 90%以上的單日觸發隔天就恢復，冷卻機制接在單日訊號後面完全沒用（撐不出
# 連續平靜天數，反而卡死在防禦模式）。改用5天累積報酬後，訊號才有真正的
# 持續性（實測平均每次觸發自然持續約3天），門檻-3%、至少持有2天是從歷史
# 回測網格搜尋抓出來的中段保守值，不是網格邊緣的「最佳」值——同一份5年
# 歷史資料驗證過訊號存在、又拿來校準參數，數字方向可信但magnitude會比
# 實際上線樂觀，保守值是刻意的選擇。
SOX_LOOKBACK_WINDOW_DAYS = 5
SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT = -3.0
SOX_RISK_OFF_MIN_HOLD_DAYS = 2

# 中華電/台灣大/遠傳——150檔候選池裡「通信網路業」分類下，sector_sub明確標註
# 「低Beta防禦」的電信運營商，跟同產業分類下的網通/光通訊元件股（智邦、聯亞
# 等，貼著AI資本支出景氣循環走）行為完全相反，只能用個股白名單，不能用
# sector_main或sector_sub整個分類去篩。
TELECOM_DEFENSIVE_WHITELIST = ["2412", "3045", "4904"]
SEMICONDUCTOR_SECTOR_NAME = "半導體業"
SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER = 0.5  # 半導體類股的配置分數打五折
TELECOM_DEFENSIVE_MINIMUM_WEIGHT_PCT = 0.05  # 電信三雄保底拿到的配置比例（從半導體打五折釋出的資金裡撥）


# ---------------------------------------------------------------------------
# 技術指標參數（對應 prompts/selector.txt、strategist.txt）
# ---------------------------------------------------------------------------
MA_SHORT_WINDOW = 20  # 短期均線天數
MA_LONG_WINDOW = 60  # 長期均線天數
KD_RSV_WINDOW = 9  # KD 指標 RSV 計算的觀察天數
KD_SMOOTHING_COM = 2  # KD 平滑使用的 EWM com 參數（見專案 CLAUDE.md 範例）
KD_PERCENTILE_LOOKBACK_DAYS = 120  # 計算 K 值 90/10 分位數的回溯天數
OVERBOUGHT_PERCENTILE = 0.9  # K 值超買分位線
OVERSOLD_PERCENTILE = 0.1  # K 值超賣分位線

# 選股 / 買賣訊號條件（對應 prompts/selector.txt、strategist.txt 的核心規則）
MA_GOLDEN_CROSS_STRONG_RATIO = 1.01  # MA20 > MA60 * 此比例 視為「強勢上漲」
MA_GOLDEN_CROSS_NORMAL_RATIO = 1.00  # MA20 > MA60 * 此比例 視為「中等訊號」
LARGE_MARKET_DECLINE_PCT = -0.03  # 大盤跌幅超過此值視為「大跌日」

# 停損規則（strategist.txt 類型 1 - 硬停損）
HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT = -0.05  # 跌幅超過 -5% 觸發，賣 50%
HARD_STOP_LOSS_FULL_TRIGGER_PCT = -0.07  # 跌幅超過 -7% 觸發，全賣
# 2026-10-18（#25）：-5% 減碼只對 Full 部位做一次，之後標成 Half_Hold，只剩 -7% 全賣。
# 原因：賣出不改 avg_cost，賠幅一直在 -5% 以下，每天都再砍一半（2303 10/07–10/12 連砍三次剩 1/8）。

# 【2026-09-28 換手率修正】用真實8天log重放驗證過（見commit 13233bc 的
# strategist_turnover_backtest.py）：換手率過高的大宗來源不是「賣出後很快買回」，是
# 「同一檔股票連續好幾天都被判定超買，每天都再賣一次50%」——K值是0-100的
# 有界指標，強勢股一旦發動很容易長期貼著90分位線鈍化，導致超買訊號對同一
# 部位反覆觸發。修正雙管齊下：① 超買偵測改用布林通道%B（沒有K值那種天花板
# 鈍化問題）② 用「倉位標籤」狀態機讓同一部位的超買理由只觸發一次，直到整個
# 出清重新進場才解鎖。額外加最短持有天數，避免剛買進就被技術性賣出訊號洗掉。
# 用同一份8天真實資料驗證：現狀規則8天內SELL 32次，三項合併後降到18次。
MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL = 3  # 持有未滿此天數，超買/趨勢反轉賣出先不執行（硬停損不受影響）

# BUY↔HOLD 連續確認（#6，2026-10-18 使用者選定）：三項買入條件要連續 N 天跟目前狀態
# 不同才切換 BUY↔HOLD。練習期 18 天 32 檔翻轉 78 次、35% 只維持 1 天，主因 KD 交叉（60%）。
# 9/22–10/16 回放（都已套用 HOLD 閘門）：
# | 組別 | 翻轉 | 來回交易 | 成本 | 現金最高 |
# | 現況 | 65 | 21 | 913萬 | 19.7% |
# | KD 遲滯帶 ±5 | 63 | 26 | 870萬 | 19.7% |
# | 連續 2 天（採用） | 39 | 14 | 681萬 | 18.8% |
# | 連續 3 天 | 27 | 14 | 700萬 | 23.6%（離官方 25% 太近） |
# 硬停損、超買、趨勢反轉賣出不受影響，照常當天執行。
BUY_SIGNAL_CONFIRM_DAYS = 2
SIGNAL_HISTORY_DAYS = 10  # 往回看幾天的指標，推出「目前確認的狀態」
# 信心度看確認後的狀態（#27 ③，2026-10-18 使用者選定）：確認是 BUY 就固定給三項條件全滿足的信心度。
# 原本照當天條件數給 0.9／0.65，確認期間每天跳，Allocator 跟著加減碼（回放 10 筆、4 筆 5 日內買回）。
# 規則版與 LLM 輸出都覆蓋。預設關閉＝現況，回放確認後才打開。
CONFIRMED_BUY_CONFIDENCE_ENABLED = False

BB_WINDOW = 20  # 布林通道天數，跟 MA_SHORT_WINDOW 同一個窗口方便對照
BB_STD_MULTIPLIER = 2.0  # 布林通道標準差倍數（業界慣例）
BB_OVERBOUGHT_PCT_B_THRESHOLD = 1.0  # %B（收盤價相對通道的位置）> 此值，代表收盤價已站上通道上軌，視為超買

# 賣後記憶（#25，2026-10-18 使用者選定）：練習期 42 次賣出有 33 次 3 天內買回。
# 9/22–10/16 回放（16 天，規則版；都含「停損只減碼一次」）：
# | 組別 | 來回交易 | 成本 | 淨值差（vs main） | 合規 | 現金最高 |
# | main（改前） | 14 | 686萬 | — | 全過 | 18.8% |
# | 只修停損 | 16 | 685萬 | −117萬 | 全過 | 18.8% |
# | Half_Hold 不准加碼（採用） | 5 | 648萬 | +400萬 | 全過 | 18.8% |
# | Half_Hold 加碼重開警報 | 16 | 699萬 | −129萬 | 全過 | 18.8% |
# | 不准加碼＋%B≤0.9 | 9 | 725萬 | +289萬 | 1 天沒過 | 25.6%（超過官方 25%） |
# | 不准加碼＋%B≤0.8 | 2 | 544萬 | +700萬 | 2 天沒過 | 29.6% |
# | 不准加碼＋冷卻 3 天 | 跟「不准加碼」完全一樣（這段資料沒有全賣後 BUY 買回的案例） |
# %B 門檻收緊會讓 BUY 只剩 2～3 檔、現金超標，維持 1.0；剩下的來回交易都來自 Allocator 調配置。
BUY_MAX_PCT_B = 1.0  # BUY 的「不超買」條件 %B ≤ 此值；跟超買賣出線分開，才能留緩衝
# 已減碼過（Half_Hold）的持股遇到 BUY：allow＝照常加碼、block＝不准加碼（當 HOLD）、
# rearm＝可以加碼，並把標籤改回 Full、清空 breakout_seen（超買／死叉減碼重新生效）
HALF_HOLD_ADD_ON_ALLOW = "allow"
HALF_HOLD_ADD_ON_BLOCK = "block"
HALF_HOLD_ADD_ON_REARM = "rearm"
HALF_HOLD_ADD_ON_POLICY = HALF_HOLD_ADD_ON_BLOCK
REENTRY_COOLDOWN_TRADING_DAYS = 0  # 全賣後幾個交易日內不准再買回（0＝不冷卻）


# ---------------------------------------------------------------------------
# 選股數量（Selector / Compliance 共用）
# ---------------------------------------------------------------------------
SELECTOR_TARGET_MIN = 20
SELECTOR_TARGET_MAX = 30
# 候補名單檔數：Layer3 Stage2 排在最終名單後面的股票，給 Allocator 補檔數用，平常不配錢。
# 2026-10-21 空手起跑模擬：主名單可補 15 檔、需要補 14 檔，只剩 1 檔緩衝；加 10 檔候補，
# 半導體防禦或安全閥多擋幾檔時仍補得滿。
SELECTOR_BENCH_SIZE = 10

# ---------------------------------------------------------------------------
# 現金安全水位（Allocator / Risk Checker / Compliance Checker 共用）
# ---------------------------------------------------------------------------
# 官方唯一硬規則：現金部位必須小於投組淨值 25%（見 CASH_RATIO_MAX），
# 沒有官方下限。10%-15% 這個範圍不是規則，是自己抓的操作安全水位——
# 現金太貼近 25% 上限風險高（整股交易捨入誤差會讓實際現金比例偏高，見
# compliance_checker.py 現金反饋抓中點的說明），現金放太多又會拖累方案A
# 「報酬最大化」的目標，所以日常操作抓在這個範圍，不是合規要求。
CASH_SAFETY_TARGET_MIN = 0.10
CASH_SAFETY_TARGET_MAX = 0.15
CASH_SAFETY_TARGET_MID = (CASH_SAFETY_TARGET_MIN + CASH_SAFETY_TARGET_MAX) / 2
CASH_SAFETY_BUFFER = CASH_SAFETY_TARGET_MID - CASH_SAFETY_TARGET_MIN  # 現金反饋的目標一律抓「門檻 + 這個緩衝」，不卡在門檻邊界上

# 容忍區間（2026-10-12）：已持有、只是加減碼的股票，調整金額小於淨值的這個比例就不動。
# 原本每天幾乎每檔都微調（練習資料 11 天平均 27.4 檔／天，10/8 剛好撞到 30），
# 白付手續費又逼近 D-Plan 決策 30 筆上限。用同一段資料試算：1% 時平均降到 5.9 檔／天、
# 最多 12 檔，交易成本少 34%，現金與單股上限都沒有因此超標。
NO_TRADE_BAND_PCT = 0.01
# D-Plan schema 的 decisions／orders 上限：v4.2 是 30，v4.3 放寬到 60（no_trade_decisions 仍是 30）。
# 「當天有動到的股票」包含賣出的，換股日（出清＋新買＋加減碼）可能超過持股上限 30 檔，
# 超過 schema 上限整份 D-Plan 結構驗證不過，所以留著這道保險。
DPLAN_MAX_DAILY_CHANGES = 60


# ---------------------------------------------------------------------------
# 配置計算（agents/allocator/）
# ---------------------------------------------------------------------------
TARGET_INVESTMENT_RATIO = 1 - CASH_SAFETY_TARGET_MID  # 基礎投資率，現金抓安全水位中點
TSMC_STOCK_CODE = "2330"
TSMC_ALLOCATION_LIMIT = 0.25  # 2330 單支配置上限
OTHER_STOCK_ALLOCATION_LIMIT = 0.10  # 其他單支配置上限
SELL_HALF_POSITION_RATIO = 0.5  # 「賣 50%」的比例
# 非 SELL 股票單日配置變動上限（限制帳第 3 級）：Allocator 每天從分數重算，不限制的話信號翻轉
# 會讓一檔單日跳十幾個百分點（台積電曾 15%→3.8%，手續費 50 萬）
MAX_DAILY_ALLOCATION_SHIFT_PCT = 0.05
# BUY 鎖（#27）：BUY 信號的持股目標不低於目前持股，只有單股上限、現金水位、合規反饋能減碼。
# 9/22–10/16 回放：33 筆 Allocator 調配置的賣出，20 筆信號是 BUY。預設關閉＝現況，回放確認後才打開。
ALLOCATOR_BUY_LOCK_ENABLED = False


# ---------------------------------------------------------------------------
# 風險評估（risk_checker.txt）
# ---------------------------------------------------------------------------
RISK_SCORE_ACCEPT_THRESHOLD = 5.0  # risk_score >= 此值 → 需要反饋調整
RISK_SCORE_LOW_MAX = 2.0  # 0-2 分：低風險（GREEN）
RISK_SCORE_MEDIUM_MAX = 5.0  # 2-5 分：中等風險（YELLOW）
RISK_SCORE_HIGH_MAX = 8.0  # 5-8 分：較高風險（ORANGE），> 8 為高風險（RED）

SINGLE_STOCK_WARN_RATIO = 0.15  # 單支占比 > 15%：集中風險 (+1 分)
SINGLE_STOCK_HIGH_RATIO = 0.20  # 單支占比 > 20%：高度集中風險 (+2 分)

INDUSTRY_WARN_RATIO = 0.50  # 單一產業占比 > 50%：產業風險 (+1 分)
INDUSTRY_HIGH_RATIO = 0.60  # 單一產業占比 > 60%：產業過度集中 (+2 分)

MIN_AVERAGE_HOLDING_RATIO = 0.02  # 平均持股 < 2%：手續費風險 (+0.5 分)

CASH_INSUFFICIENT_RATIO = CASH_SAFETY_TARGET_MIN  # 現金低於安全水位下限：應急不足 (+1 分)
CASH_LOW_FOR_VOLATILE_MARKET_RATIO = 0.20  # 大跌/高波動時，現金應 > 此值

MAX_RISK_CHECK_RETRIES = 2  # Risk Checker 反饋 Allocator 的最大次數


# ---------------------------------------------------------------------------
# 合規檢查（compliance_checker.txt）
# ---------------------------------------------------------------------------
CASH_RATIO_MAX = 0.25  # 官方硬規則：現金部位必須 < 投組淨值 25%，沒有官方下限
# 限制帳讓步的觸發線（ADR-0013）：規劃現金超過這條就開始讓步。比 25% 低一個緩衝，
# 因為整股捨入只會讓實際現金比規劃高
CASH_RELAX_TRIGGER_RATIO = CASH_RATIO_MAX - CASH_SAFETY_BUFFER
ROUNDING_TOLERANCE = 0.001  # 舍入誤差容許值（< 0.1%）

# Active Share（主動投資比率）：投組前 ACTIVE_ETF_HOLDINGS_TOP_N 大持股，
# 跟「每一檔」目前市面上流通的主動型 ETF 前 ACTIVE_ETF_HOLDINGS_TOP_N 大持股
# 相比，Active Share 都不能低於這個值（競賽官方硬規則）。
# 官方公式：Active Share = 1/2 × Σ |Wi(投資組合) − Wi(Benchmark)|，
# 算在兩邊前N大持股的聯集上，權重用占整個投組/基金的實際比例（不重新正規化）。
# 越低代表跟那檔 ETF 持股越像。任何一檔 ETF 算出來低於此門檻就算違規。
# 主動型 ETF 清單與持股權重見 data/active_etf_holdings.json。
#
# 【2026-10-07 主辦方公告（簡訊通知，不是新版比賽辦法檔案；repo 裡的比賽辦法 PDF 與已封存的 docs/archive/Rules.md 仍是舊版「前10大、20%」）】
# 主辦方考量主動式ETF持股多
# 集中大型權值股/特定產業，比較前10大易誤判，宣布改成「比較前15大持股，
# Active Share低於15%才算違規」——門檻改成0.15，比較範圍改成
# ACTIVE_ETF_HOLDINGS_TOP_N=15。原本data/active_etf_top10_holdings.json是
# 2026-09-19人工抓的、卡死在前10大沒有更新機制，已經換成
# update_active_etf_holdings.py自動抓 Fundmeow 的完整持股清單（見該檔案
# 說明），可以抓到前15大甚至更多，不再受限於「只能比前10大」，main.py每天
# 執行時會自動呼叫更新，也可以獨立執行。
ACTIVE_SHARE_MINIMUM_RATIO = 0.15

# Active Share 違規時的精確反饋（2026-09-25 補上，取代原本「沒有具體調整指令」
# 的已知缺口）：優先降低「投組前10大」裡跟最差那檔ETF重疊最深的持股權重，
# 不是整個排除——這幾檔是把 Active Share 拉低最多的元凶（我們的權重跟ETF的
# 權重太接近，見 agents/compliance_checker.py 的 check_active_share()）。
ACTIVE_SHARE_TRIM_RATIO = 0.5  # 每次反饋把重疊股的配置砍掉這個比例，不是砍到0
ACTIVE_SHARE_ADJUSTMENT_MAX_STOCKS = 5  # 一次最多調整幾檔，避免單輪反饋動太多股票難以歸因

MAX_COMPLIANCE_CHECK_RETRIES = 2  # Compliance 反饋 Allocator 的最大次數


# ---------------------------------------------------------------------------
# 選股階段的 Active Share 預防措施（selector.txt）
# ---------------------------------------------------------------------------
# 這不是官方規則本身（官方規則只看 Allocator 配完權重後的前 15 大，見上面
# ACTIVE_SHARE_MINIMUM_RATIO），是選股當下的預防性提示：一檔股票如果在很多
# 檔主動型 ETF 的前十大都有出現，代表它是「市場共識持股」，投組一旦持有這種
# 股票，不管哪一檔 ETF 來比對，Active Share 都容易被拖低（同時拖低對所有 ETF
# 的分數，不是只影響一檔）。門檻用比例不用絕對檔數，這樣主動型 ETF 清單增減
# 時不用跟著調參數。研究過候選池 40 檔的實際分布：0050 等大型權值股（如
# 2330）落在 9 成以上，其餘多數股票落在 2 成以下，0.45 抓在這個斷點上，
# 只標記真正「到處都是」的極端案例，不會錯殺一般個股。
#
# 方案 A（報酬優先策略）定案後，這個門檻從「同層級內的排序 tie-break」升級成
# 「硬性風控」：is_crowded = true 的股票直接排除，不再進入候選，跟「超買／
# 近期連續下跌」這兩個技術面規避條件同一等級（見 agents/selector.py
# is_excluded_by_crowdedness()）。
ACTIVE_ETF_CROWDEDNESS_HIGH_RATIO = 0.45


# ---------------------------------------------------------------------------
# 方案 A：報酬優先選股策略（selector.txt、agents/allocator/）
# ---------------------------------------------------------------------------
# 比賽用最終 NAV（扣完手續費、證交稅後的終值）排名，不是風險調整後報酬，
# 波動本身不扣分。競賽硬規則（20-30 檔、單股上限、現金比例、Active Share）
# 已經強制做到分散，所以選股／配置權重都直接看「預期報酬」最大化，不用
# 再疊加夏普值那種「報酬要穩定」的偏好，選股排序跟配置權重改用歷史報酬率
# （data/historical_return.json）。歷史夏普值（原 historical_sharpe.json）
# 2026-09-26 確認整條線都沒人讀取後已經清掉，不再保留。
#
# 报酬率一樣來自同一段 6 年回測（跟夏普值同源、同樣有過擬合風險，見
# agents/selector.py 模組文件），樣本太小（交易次數太少）的股票用可信度打折，
# 避免「6 年只交易幾次、剛好賭對」的極端值被誤判成優質股。
RETURN_CREDIBILITY_TRADES_FULL = 20  # 6 年交易次數達到這個數字，可信度視為滿分 1.0


# ---------------------------------------------------------------------------
# 交易成本（compliance_checker.txt、agents/allocator/）
# ---------------------------------------------------------------------------
# 主辦方公告：NAV 是收盤後扣除手續費、證交稅計算，用牌告費率（不是網路券商
# 折扣價）。手續費買賣雙邊都收，證交稅只有賣出才收，這是台股現股交易的標準
# 稅費結構。
BROKERAGE_FEE_RATE = 0.001425  # 手續費 0.1425%，買賣雙邊都收
SECURITIES_TRANSACTION_TAX_RATE = 0.003  # 證交稅 0.3%，只有賣出收

# 整股交易：台股現股買賣只能用「張」（1000 股）為單位下單，不能零股交易
# （見 prompts/compliance_checker.txt「有零股？NO → PASS」）。
SHARES_PER_LOT = 1000


# ---------------------------------------------------------------------------
# API 重試策略（gemini_client.py）
# ---------------------------------------------------------------------------
GEMINI_TIMEOUT_RETRY_DELAYS_SECONDS = [2, 4, 8]  # 超時重試：等待 2 / 4 / 8 秒
GEMINI_RATE_LIMIT_RETRY_DELAY_SECONDS = 10  # 速率限制重試：等待 10 秒（只重試 1 次）
# 單次呼叫逾時：只防連線卡住、永遠不回（#2），不是用來限速——每晚 19:00～隔日 08:55
# 時間窗夠寬，正常一次 2～65 秒，變慢也只到幾分鐘，所以不另設整體時間上限。
GEMINI_REQUEST_TIMEOUT_SECONDS = 120

# LLM 輸出格式重試（不同於上面的網路層重試）：
# LLM 回傳的 JSON 格式錯誤，或格式對但語意超出合理範圍（如 confidence=5.0），
# 允許「請你修正後重新輸出」這種糾正式重試的次數；超過後退回確定性規則邏輯。
# 這個計數跟 risk_attempt / compliance_attempt 那種業務反饋重試是分開的兩件事。
MAX_LLM_FORMAT_RETRIES = 1

# D-Plan 推論由 LLM 撰寫＋規則檢查＋LLM 審查（utils/dplan/inference_narrator.py）。
# 關掉或 LLM 不可用時退回程式模板文字；重寫次數用完仍不過的那檔也退回模板。
ENABLE_LLM_INFERENCE = os.getenv("ENABLE_LLM_INFERENCE", "true").lower() == "true"
INFERENCE_MAX_REWRITES = 2  # 第一次寫完不過，最多再重寫 2 次
INFERENCE_NARRATOR_MAX_WORKERS = 6  # 各檔平行撰寫的執行緒數；太多容易撞到速率限制


# ---------------------------------------------------------------------------
# D-Plan 每日繳交（utils/dplan/，見 official_doc/D-Plan_撰寫指南_v4.3.md）
# ---------------------------------------------------------------------------
# 隊伍代號由主辦方配發，照抄，不自行改動。跟 GOOGLE_API_KEY 一樣放 .env，
# 不寫死在程式碼裡；沒設定就是空字串，utils/dplan/builder.py 會直接拒絕產出檔案，
# 不會生出一份 team_id 是空字串的 D-Plan。
TEAM_ID = os.getenv("TEAM_ID", "")


# ---------------------------------------------------------------------------
# 台灣證券交易所國定假日休市日（utils/runtime/trading_calendar.py）
# ---------------------------------------------------------------------------
# 不含週六日（週末另外用 is_weekend() 擋）。沒有公式可以算，每年要對照 TWSE
# 公告的休市日曆手動維護。2026-09-25 補上前踩過真實的坑：main.py 沒加
# --date 時預設用系統當天日期，這份清單當時只列了競賽期間（10/26起）的日期，
# 讓中秋節（休市日、不在清單裡）被當成正常交易日執行——yfinance 對休市日
# 會悄悄回傳前一個交易日的舊收盤價（不會報錯），系統就拿這份假資料算出一筆
# 幻影交易，真的回寫進 data/current_portfolio.json。現在整年2026的休市日都要
# 補齊，不能只列競賽期間，因為比賽開始前這段時間本來就會用真實日期跑練習。
TWSE_MARKET_HOLIDAYS = {
    "2026-09-25",  # 中秋節放假
    "2026-09-28",  # 孔子誕辰紀念日 / 教師節放假
    "2026-10-09",  # 國慶日補假
    "2026-10-26",  # 臺灣光復節補假
    "2026-12-25",  # 行憲紀念日放假
}

