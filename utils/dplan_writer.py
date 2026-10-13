"""D-Plan 每日繳交 JSON 產生器

對應 official_doc/D-Plan_撰寫指南_v4.3.md 與 D-Plan.schema_v4.3.json（schema_version 4.3）。這裡刻意不重寫任何
Agent 的決策邏輯，只從 pipeline 跑完的 final_state（Selector/Strategist/
Allocator/Risk/Compliance/MetaAgent 已經算出來的東西）機械式組出 sources→
observations→market_view→inferences→decisions/no_trade_decisions→orders→
agent_metadata 這個引用鏈——這樣 inferences 的 logic 才會是 Agent 真正產出的
推理文字（stock_details[code]["reason"]、signal_analysis[code]["reasoning"]），
不是為了湊 schema 事後編的說法。

market_view.posture 也是同樣的精神：從 allocation_summary 實際算出來的淨買賣
方向、現金比例反推，不是先驗宣告——天生不會發生「嘴上防禦、手上激進」這種
矛盾（見反例 D-Plan_TEAM_043_2026-10-27.json 的 [C9]），因為寫的就是事後真實
數字，不是預先喊的口號。

funding_for（資金調度型賣出標記）這次刻意不做：指南明講「沒有資金缺口就不要
標記」，在單一現金池記帳模型下要精確判斷「拿掉這筆賣出重算現金會不會真的跌破
宣告下限」容易做出似是而非的標記，寧可先留白，符合指南的安全預設。

validate_dplan() 分兩層把關：結構層直接拿主辦方官方 schema 驗（時間格式、
values 只收數字、字數上下限、ticker 格式…這些手寫很容易漏）；語意層再把指南裡
明講「會被拒收」但 schema 表達不了的規則（引用鏈完整、持股覆蓋完整、超賣）寫成
程式碼把關。主辦方若釋出 verify_dplan.py，應再接進來對照一次。
"""

import hashlib
import json
import math
from functools import lru_cache
from datetime import datetime, timedelta, timezone
from pathlib import Path

from jsonschema import Draft202012Validator

from agents.allocator import load_layer2_scores
from agents.compliance_checker import check_cash_ratio, check_single_stock_limit, check_stock_count
from agents.selector import calculate_crowdedness
from config import settings
from utils import tpex_data, twse_data
from utils.market_data import ORDER_SIZING_SOURCE_TPEX, ORDER_SIZING_SOURCE_TWSE
from utils.holdings_reconciliation import fetch_official_holdings

TAIPEI_TZ = timezone(timedelta(hours=8))

BUY, ADD, TRIM, SELL_ALL = "BUY", "ADD", "TRIM", "SELL_ALL"
ORDER_BUY, ORDER_SELL = "BUY", "SELL"

# 官方 schema 的字數限制：太短/太長都會被結構層拒收
INFERENCE_LOGIC_MIN_LENGTH = 20
INFERENCE_LOGIC_MAX_LENGTH = 1000
SHORT_TEXT_MAX_LENGTH = 300  # no_trade_decision.reason、decision.risk_check、order.derivation_detail


class DPlanValidationError(Exception):
    """D-Plan 送出前驗證沒過時拋出，列出每一條沒通過的原因。"""


def _to_iso(moment: datetime) -> str:
    """官方 timestamp 格式要求 offset 帶冒號（+08:00）；strftime 的 %z 只會給 +0800，
    會被 schema 拒收，所以一律走 isoformat。"""

    return moment.isoformat(timespec="seconds")


def now_taipei_iso() -> str:
    return _to_iso(datetime.now(TAIPEI_TZ))


def _iso_at_taipei(date: str, time_str: str = "13:30:00") -> str:
    """交易日 + 台北時間某個時刻，組成官方要求的 ISO 格式（含 +08:00 offset）。"""

    naive = datetime.strptime(f"{date} {time_str}", "%Y-%m-%d %H:%M:%S")
    return _to_iso(naive.replace(tzinfo=TAIPEI_TZ))


def _file_mtime_iso(path: Path) -> str:
    try:
        mtime = datetime.fromtimestamp(path.stat().st_mtime, tz=TAIPEI_TZ)
    except OSError:
        return now_taipei_iso()
    return _to_iso(mtime)


def _read_active_etf_as_of_date() -> str:
    try:
        with open(settings.ACTIVE_ETF_HOLDINGS_PATH, encoding="utf-8") as f:
            return json.load(f).get("as_of_date", "")
    except (OSError, json.JSONDecodeError):
        return ""


# ---------------------------------------------------------------------------
# ① sources
# ---------------------------------------------------------------------------


# 前日收盤價的出處 → source_id；查不到交易所數字時退回 yfinance（S2）
SOURCE_ID_BY_PRICE_SOURCE = {ORDER_SIZING_SOURCE_TWSE: "S1", ORDER_SIZING_SOURCE_TPEX: "S5"}
YFINANCE_SOURCE_ID = "S2"
ACTIVE_ETF_SOURCE_ID = "S3"
LAYER2_SOURCE_ID = "S4"
SOX_SOURCE_ID = "S6"
SOX_QUOTE_URL = "https://finance.yahoo.com/quote/%5ESOX"
# 美股收盤（美東 16:00）換算台北時間是隔天清晨 04:00（夏令）或 05:00（冬令），取較晚的時點
US_CLOSE_IN_TAIPEI_NEXT_DAY = "05:00:00"
LAYER2_CODE_PATH = "stock_selection/layer2_filter.py"


def _us_close_in_taipei_iso(us_trade_date: str) -> str:
    next_day = (datetime.strptime(us_trade_date, "%Y-%m-%d") + timedelta(days=1)).strftime("%Y-%m-%d")
    return _iso_at_taipei(next_day, US_CLOSE_IN_TAIPEI_NEXT_DAY)


def build_sources(date: str, price_basis_date: str, sox_as_of_date: str | None) -> list[dict]:
    """列出這次 pipeline 實際用到的資料源，S1~S6 順序固定，對應到後面
    observations 的 source_ref。S6（^SOX）只有抓得到美股資料時才列。

    price_basis_date 是前日收盤價（委託股數公式用的價格）所屬的交易日，
    S1/S2/S5 的 content_as_of 都是這天收盤——T 開盤前寫 D-Plan 時，資料
    描述的是 T-1，不是 T。

    【2026-10-12】S3 改填 vendor：Fundmeow 是彙整網站不是投信本身，指南
    「看內容性質」的原則下，數字資料表屬 vendor。原本的 S4（舊方案A 的
    historical_return.json 回測報酬）已經不參與配置，移除；S4 改成 Layer2
    多因子評分——observation 的主要佐證數字（layer2_score_pct）原本沒有
    對應來源。
    """

    etf_as_of_date = _read_active_etf_as_of_date() or date

    sources = [
        {
            "source_id": "S1",
            "authority": "twse",
            "name": "TWSE 每日收盤行情（上市個股前日收盤價，委託股數公式用）",
            "url": twse_data.TWSE_DAILY_CLOSE_ALL_URL,
            "content_as_of": _iso_at_taipei(price_basis_date),
            "fetched_at": now_taipei_iso(),
        },
        {
            "source_id": "S2",
            "authority": "vendor",
            "name": "Yahoo Finance 個股與大盤代理（0050）歷史 OHLC，供均線/KD/布林通道使用",
            "url": "https://finance.yahoo.com",
            "content_as_of": _iso_at_taipei(price_basis_date),
            "fetched_at": now_taipei_iso(),
        },
        {
            "source_id": ACTIVE_ETF_SOURCE_ID,
            "authority": "vendor",
            "name": "主動型 ETF 前 N 大持股權重（Fundmeow 彙整之公開資料，每日由 update_active_etf_holdings.py 抓取）",
            "url": settings.ACTIVE_ETF_HOLDINGS_SOURCE_URL,
            "content_as_of": _iso_at_taipei(etf_as_of_date, "00:00:00"),
            "fetched_at": now_taipei_iso(),
        },
        {
            "source_id": LAYER2_SOURCE_ID,
            "authority": "other",
            "name": (
                "內部 Layer2 多因子評分（自產資料：以 TWSE/TPEx 月營收、三大法人買賣超與 yfinance 價量，"
                f"依 {LAYER2_CODE_PATH} 計算動能／法人籌碼／營收加速度，輸出 stock_selection/output/layer2_candidates.csv）"
            ),
            "url": f"{settings.PROJECT_REPO_BLOB_URL}/{LAYER2_CODE_PATH}",
            "content_as_of": _file_mtime_iso(settings.LAYER2_CANDIDATES_PATH),
            "fetched_at": now_taipei_iso(),
        },
        {
            "source_id": "S5",
            "authority": "tpex",
            "name": "TPEx 上櫃股票每日收盤行情（上櫃個股前日收盤價，委託股數公式用）",
            "url": tpex_data.TPEX_DAILY_CLOSE_QUOTES_URL,
            "content_as_of": _iso_at_taipei(price_basis_date),
            "fetched_at": now_taipei_iso(),
        },
    ]
    if sox_as_of_date:
        sources.append(
            {
                "source_id": SOX_SOURCE_ID,
                "authority": "vendor",
                "name": "Yahoo Finance 費城半導體指數（^SOX）日收盤，供半導體 risk-off 防禦訊號使用",
                "url": SOX_QUOTE_URL,
                "content_as_of": _us_close_in_taipei_iso(sox_as_of_date),
                "fetched_at": now_taipei_iso(),
            }
        )
    return sources


# ---------------------------------------------------------------------------
# ② observations
# ---------------------------------------------------------------------------


def _numeric_values(raw_values: dict) -> dict:
    """官方 schema 的 values 只收數字：bool、字串、缺值（None）都會被拒收。
    非數字的資訊已經寫在 statement 裡，這裡直接濾掉，不硬轉成假數字。
    """

    return {
        key: value
        for key, value in raw_values.items()
        if isinstance(value, (int, float)) and not isinstance(value, bool)
    }


def _build_market_observation(obs_id: str, market_condition: dict) -> dict:
    change_pct = market_condition.get("index_change_pct", 0.0)
    volatility = market_condition.get("volatility_level", "NORMAL")
    is_large_decline = market_condition.get("is_large_decline", False)
    statement = (
        f"大盤代理（0050）今日漲跌 {change_pct:+.2%}，波動度 {volatility}"
        + ("，達大跌日門檻" if is_large_decline else "")
    )
    return {
        "obs_id": obs_id,
        "source_ref": ["S2"],
        "topic": "tw_market",
        "statement": statement,
        # 波動度等級、是否大跌日不是數字，已寫在 statement，不放進 values
        "values": _numeric_values({"index_change_pct": change_pct}),
    }


def _build_sox_observation(obs_id: str, semiconductor_risk_off: dict) -> dict | None:
    """^SOX 近 N 日累積報酬與半導體防禦模式狀態；抓不到美股資料時回傳 None（不列這筆）。"""

    cumulative_return_pct = semiconductor_risk_off.get("sox_cumulative_return_pct")
    if cumulative_return_pct is None:
        return None
    threshold_pct = settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT
    defense_state = "啟動中" if semiconductor_risk_off.get("active") else "未啟動"
    statement = (
        f"費城半導體指數（^SOX）截至美股 {semiconductor_risk_off.get('sox_as_of_date')} 近 "
        f"{settings.SOX_LOOKBACK_WINDOW_DAYS} 個交易日累積報酬 {cumulative_return_pct:+.2f}%"
        f"（防禦門檻 {threshold_pct:+.1f}%），半導體 risk-off 防禦模式{defense_state}"
    )
    return {
        "obs_id": obs_id,
        "source_ref": [SOX_SOURCE_ID],
        "topic": "us_market",
        "statement": statement,
        "values": _numeric_values(
            {
                "sox_cumulative_return_pct": round(cumulative_return_pct, 4),
                "risk_off_threshold_pct": threshold_pct,
                "lookback_trading_days": settings.SOX_LOOKBACK_WINDOW_DAYS,
            }
        ),
    }


def _compute_stock_facts(code: str, indicators: dict, active_etf_holdings: dict, layer2_scores: dict) -> dict:
    """重新算一份可靠的個股事實，不依賴 stock_details 裡的技術面/歷史報酬欄位。

    stock_details 是 Selector 的輸出，LLM 路徑成功時整包直接是 LLM 自己產出的
    JSON——實測發現 LLM 常常只回傳 reason/signal_strength/credibility_weighted_
    return，不會把 ma20_ma60_ratio/k_value/d_value/historical_return/crowdedness
    這些原始數字照抄回來（規則版 fallback 才會有完整欄位）。D-Plan 的
    observations 是「事實」，不能因為 LLM 沒抄而變成 None，所以這裡直接用
    market_data / active_etf_holdings / Layer2 分數這些永遠可靠的原始
    資料源重算，順便重用 agents.selector 裡已經驗證過的公式，不重新發明一次。

    【2026-09-24】layer2_score_pct 取代 credibility_weighted_return 成為主要
    佐證數字：後者算的 historical_return 是舊方案A股票池，跟 stock_selection
    Layer1-3 的新候選股大半不重疊，繼續把它當「事實」放進 observations 會誤導
    （例如顯示「6年歷史報酬率0.0%」，但這檔股票其實是Layer2高分股，只是剛好
    不在舊回測池裡）。2026-10-12 起 historical_return 完全不進 D-Plan。
    """

    ma20 = indicators.get("MA20")
    ma60 = indicators.get("MA60")
    ma20_ma60_ratio = round(ma20 / ma60, 4) if ma20 and ma60 else None
    return {
        "ma20_ma60_ratio": ma20_ma60_ratio,
        "k_value": indicators.get("K"),
        "d_value": indicators.get("D"),
        "crowdedness": calculate_crowdedness(code, active_etf_holdings),
        "layer2_score_pct": layer2_scores.get(code, 0.0),
    }


def _previous_close_fact(indicators: dict) -> tuple[str, dict, str]:
    """前日收盤價（委託股數公式用）的敘述、數值與出處 source_id。"""

    price_source_id = SOURCE_ID_BY_PRICE_SOURCE.get(indicators.get("order_sizing_close_source"), YFINANCE_SOURCE_ID)
    previous_close = indicators.get("order_sizing_close")
    statement = f"，前日（{indicators.get('order_sizing_date')}）收盤價 {previous_close}"
    return statement, {"previous_close": previous_close}, price_source_id


def _build_stock_observation(obs_id: str, code: str, indicators: dict, has_scoring: bool, facts: dict) -> dict:
    previous_close_statement, previous_close_values, price_source_id = _previous_close_fact(indicators)
    if has_scoring:
        crowdedness = facts["crowdedness"]
        statement = (
            f"{code}：MA20/MA60={facts['ma20_ma60_ratio']}，"
            f"K={facts['k_value']}，D={facts['d_value']}，"
            f"Layer2多因子評分{facts['layer2_score_pct']:.1f}%"
            f"（動能/法人籌碼/營收加速度綜合得分比例），"
            f"主動型ETF擁擠度{crowdedness['etf_ratio']:.0%}"
        )
        values = {
            "ma20_ma60_ratio": facts["ma20_ma60_ratio"],
            "k_value": facts["k_value"],
            "d_value": facts["d_value"],
            "layer2_score_pct": facts["layer2_score_pct"],
            "etf_crowdedness_ratio": crowdedness["etf_ratio"],
        }
        source_ref = [YFINANCE_SOURCE_ID, ACTIVE_ETF_SOURCE_ID, LAYER2_SOURCE_ID]
    else:
        # 沒有候選池評分資料（多半是既有持股、今天沒被 Selector 選中），
        # 只能用原始行情數據描述，不能假裝有評分依據。
        statement = (
            f"{code}：非本次候選池評分對象（可能是既有持股但今日不在候選名單內），"
            f"MA20={indicators.get('MA20')}，MA60={indicators.get('MA60')}，"
            f"K={indicators.get('K')}，D={indicators.get('D')}"
        )
        values = {
            "MA20": indicators.get("MA20"),
            "MA60": indicators.get("MA60"),
            "K": indicators.get("K"),
            "D": indicators.get("D"),
        }
        source_ref = [YFINANCE_SOURCE_ID]

    if price_source_id not in source_ref:
        source_ref = [price_source_id] + source_ref
    return {
        "obs_id": obs_id,
        "source_ref": source_ref,
        "topic": "stock",
        "statement": statement + previous_close_statement,
        "values": _numeric_values({**values, **previous_close_values}),
    }


def build_observations(
    relevant_codes: list[str],
    market_condition: dict,
    market_data: dict,
    stock_details: dict,
    active_etf_holdings: dict,
    layer2_scores: dict,
    semiconductor_risk_off: dict,
) -> tuple[list[dict], str, str | None, dict[str, str], dict[str, dict]]:
    """回傳 (observations, market_obs_id, sox_obs_id, obs_id_by_code, facts_by_code)。

    sox_obs_id：抓不到 ^SOX 資料時是 None（不列這筆，也不列 S6 來源）。

    facts_by_code 會再傳給 build_inferences()，確保 observation 跟 inference
    講的是同一份重算過的事實，不會兩邊各自對 stock_details 做不一致的假設。
    """

    observations = []
    counter = 1

    market_obs_id = f"O{counter}"
    observations.append(_build_market_observation(market_obs_id, market_condition))
    counter += 1

    sox_obs_id: str | None = None
    sox_observation = _build_sox_observation(f"O{counter}", semiconductor_risk_off)
    if sox_observation is not None:
        sox_obs_id = sox_observation["obs_id"]
        observations.append(sox_observation)
        counter += 1

    obs_id_by_code: dict[str, str] = {}
    facts_by_code: dict[str, dict] = {}
    for code in relevant_codes:
        indicators = market_data.get(code, {})
        stock_detail = stock_details.get(code)
        has_scoring = stock_detail is not None and stock_detail.get("signal_strength") != "excluded"
        facts = (
            _compute_stock_facts(code, indicators, active_etf_holdings, layer2_scores)
            if has_scoring
            else {}
        )
        facts_by_code[code] = facts

        obs_id = f"O{counter}"
        counter += 1
        observations.append(_build_stock_observation(obs_id, code, indicators, has_scoring, facts))
        obs_id_by_code[code] = obs_id

    return observations, market_obs_id, sox_obs_id, obs_id_by_code, facts_by_code


# ---------------------------------------------------------------------------
# ③ market_view
# ---------------------------------------------------------------------------


def classify_market_regime(market_condition: dict) -> str:
    if market_condition.get("is_large_decline", False):
        return "risk_off"
    if market_condition.get("index_change_pct", 0.0) >= 0.01:
        return "risk_on"
    return "neutral"


REGIME_TO_STANCE = {"risk_off": "defensive", "risk_on": "aggressive", "neutral": "neutral"}


def determine_net_exposure_intent(allocation_summary: dict, account_value: float) -> str:
    """净買賣方向：|買-賣| <= 2% 淨值 視為 hold，超過就是 increase/reduce（指南定義）。"""

    if account_value <= 0:
        return "hold"
    net = allocation_summary.get("total_buy_cost", 0.0) - allocation_summary.get("total_sell_proceeds", 0.0)
    threshold = 0.02 * account_value
    if net > threshold:
        return "increase"
    if net < -threshold:
        return "reduce"
    return "hold"


def _describe_sox_for_market_view(semiconductor_risk_off: dict, sox_obs_id: str | None) -> str:
    if sox_obs_id is None:
        return "^SOX 資料抓取失敗，本日不判斷半導體防禦訊號。"
    cumulative_return_pct = semiconductor_risk_off.get("sox_cumulative_return_pct", 0.0)
    sentence = (
        f"費城半導體指數近 {settings.SOX_LOOKBACK_WINDOW_DAYS} 日累積 {cumulative_return_pct:+.2f}%（O:{sox_obs_id}，"
        f"門檻 {settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT:+.1f}%）"
    )
    if semiconductor_risk_off.get("active"):
        return (
            sentence + f"，半導體 risk-off 防禦模式啟動：半導體配置乘以 "
            f"{settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER}，釋出資金優先撥給電信防禦股。"
        )
    return sentence + "，未達防禦門檻，半導體配置不調整。"


def _build_market_counter_evidence(regime: str, semiconductor_risk_off: dict) -> str | None:
    """半導體防禦模式啟動、但大盤（0050）判定不是 risk_off 時，兩個訊號方向相反，照實列出。

    regime 只看 0050，不因為 SOX 改判——防禦模式只調整半導體權重，整體淨買賣
    方向（posture）不一定跟著轉空，硬把 regime 改成 risk_off 反而會讓宣告跟
    委託方向看起來矛盾。
    """

    if semiconductor_risk_off.get("active") and regime != "risk_off":
        cumulative_return_pct = semiconductor_risk_off.get("sox_cumulative_return_pct")
        decline_text = f"近 {settings.SOX_LOOKBACK_WINDOW_DAYS} 日 {cumulative_return_pct:+.2f}%" if cumulative_return_pct is not None else "前期觸發"
        return f"費城半導體指數{decline_text}、半導體防禦模式啟動，與大盤代理判定的 {regime} 方向相反"
    return None


def build_market_view(
    market_condition: dict,
    market_obs_id: str,
    allocation_summary: dict,
    account_value: float,
    sox_obs_id: str | None = None,
    semiconductor_risk_off: dict | None = None,
) -> dict:
    """posture 從實際算出來的 allocation_summary 反推，不是先驗宣告——見模組文件開頭說明。"""

    semiconductor_risk_off = semiconductor_risk_off or {}
    regime = classify_market_regime(market_condition)
    stance = REGIME_TO_STANCE[regime]
    net_exposure_intent = determine_net_exposure_intent(allocation_summary, account_value)
    cash_ratio = allocation_summary.get("cash_ratio", 0.0)
    cash_band = 0.015  # 圍繞實際現金比例的小緩衝，反映記帳/整股捨入的正常誤差
    # 官方 schema 規定區間每個值都要在 [0, 0.25]。現金合規時上界夾在 CASH_RATIO_MAX，
    # 避免例如現金 24% 加緩衝變成 25.5% 被結構層拒收。
    # 現金已經超標時（多半是 Compliance 重試用完、降級成 FAIL_BUT_PROCEED 放行）
    # 則故意不夾：硬夾會做出「下界 > 上界」的無效區間（2026-09-14 真的發生過），
    # 而且就算夾進去也只是從 schema 拒收變成 C12 拒收。誠實照寫，交給
    # validate_dplan() 擋下來不寫檔。
    upper_cap = settings.CASH_RATIO_MAX if cash_ratio <= settings.CASH_RATIO_MAX else 1.0
    target_cash_pct_range = [
        round(max(cash_ratio - cash_band, 0.0), 4),
        round(min(cash_ratio + cash_band, upper_cap), 4),
    ]

    change_pct = market_condition.get("index_change_pct", 0.0)
    over_ceiling_note = (
        f"（實際現金比 {cash_ratio:.1%} 已超過官方 {settings.CASH_RATIO_MAX:.0%} 上限，"
        "多半是合規重試用完後降級放行，詳見 compliance_check）"
        if cash_ratio > settings.CASH_RATIO_MAX
        else ""
    )
    logic = (
        f"大盤代理（0050）今日漲跌 {change_pct:+.2%}（O:{market_obs_id}），"
        f"判定為 {regime}，本日配置姿態 {stance}；"
        f"{_describe_sox_for_market_view(semiconductor_risk_off, sox_obs_id)}"
        f"本節 posture 依配置結果反推（淨買超金額、現金比例，以前日收盤價估算），"
        f"不是盤前先驗宣告。{over_ceiling_note}"
    )

    return {
        "basis_refs": [market_obs_id] + ([sox_obs_id] if sox_obs_id else []),
        "logic": logic,
        "regime": regime,
        "stance": stance,
        "posture": {
            "net_exposure_intent": net_exposure_intent,
            "target_cash_pct_range": target_cash_pct_range,
        },
        "counter_evidence": _build_market_counter_evidence(regime, semiconductor_risk_off),
    }


# ---------------------------------------------------------------------------
# ④ inferences
# ---------------------------------------------------------------------------


def _truncate(text: str, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    return text[: max_length - 1] + "…"


def _build_inference_logic(code: str, stock_detail: dict | None, signal: dict | None, stock_obs_id: str) -> str:
    parts = []
    if stock_detail and stock_detail.get("reason"):
        parts.append(stock_detail["reason"])
    if signal and signal.get("reasoning"):
        parts.append(signal["reasoning"])
    if not parts:
        return f"{code}：無額外評分/訊號說明（查無 stock_details 或 signal_analysis 推理文字）。"

    logic = "；".join(parts)
    if len(logic) < INFERENCE_LOGIC_MIN_LENGTH:
        # 規則版 fallback 的推理常只有一句（例如「（規則版）K 值超買且已持股」14 字），
        # 不到官方 20 字下限；補上它依據的事實出處，不另外編造推理內容
        logic += f"（{code} 依據 {stock_obs_id} 所列技術指標數值判斷）"
    return _truncate(logic, INFERENCE_LOGIC_MAX_LENGTH)


def _build_inference_counter_evidence(facts: dict) -> str | None:
    crowdedness = facts.get("crowdedness")
    if crowdedness and crowdedness.get("is_crowded"):
        return (
            f"與 {crowdedness.get('etf_count', 0)} 檔主動型 ETF 前十大重疊，"
            f"擁擠度 {crowdedness.get('etf_ratio', 0.0):.0%}，Active Share 風險偏高"
        )
    return None


def build_inferences(
    relevant_codes: list[str],
    stock_details: dict,
    signal_analysis: dict,
    market_obs_id: str,
    obs_id_by_code: dict[str, str],
    facts_by_code: dict[str, dict],
    sox_obs_id: str | None = None,
    risk_off_adjusted_codes: set[str] | None = None,
) -> tuple[list[dict], dict[str, str]]:
    """回傳 (inferences, inf_id_by_code)。logic 直接搬 Selector/Strategist 真正
    產出的推理文字（不是事後編的），counter_evidence 用 build_observations() 已經
    重算過的可靠事實（facts_by_code），不依賴 stock_details 裡可能被 LLM 漏抄的
    crowdedness 欄位。

    risk_off_adjusted_codes：半導體防禦模式下被 Allocator 調降配置的股票，
    它們的推論要引用 ^SOX 那筆 observation，並說明配置被調整的原因——不然
    「為什麼這檔權重變低」在引用鏈裡找不到依據。
    """

    risk_off_adjusted_codes = risk_off_adjusted_codes or set()
    inferences = []
    inf_id_by_code: dict[str, str] = {}
    for i, code in enumerate(relevant_codes, start=1):
        inf_id = f"I{i}"
        signal = signal_analysis.get(code)
        stock_detail = stock_details.get(code)
        premise_refs = [market_obs_id, obs_id_by_code[code]]
        logic = _build_inference_logic(code, stock_detail, signal, obs_id_by_code[code])
        if sox_obs_id and code in risk_off_adjusted_codes:
            premise_refs.append(sox_obs_id)
            logic = _truncate(
                logic + f"；半導體 risk-off 防禦模式啟動（{sox_obs_id}），本檔屬半導體業，"
                f"配置依規則乘以 {settings.SEMICONDUCTOR_RISK_OFF_SCORE_MULTIPLIER}",
                INFERENCE_LOGIC_MAX_LENGTH,
            )
        inferences.append(
            {
                "inf_id": inf_id,
                "premise_refs": premise_refs,
                "logic": logic,
                "counter_evidence": _build_inference_counter_evidence(facts_by_code.get(code, {})),
                "confidence": signal.get("confidence", 0.5) if signal else 0.5,
            }
        )
        inf_id_by_code[code] = inf_id
    return inferences, inf_id_by_code


# ---------------------------------------------------------------------------
# ⑤ decisions / no_trade_decisions
# ---------------------------------------------------------------------------


def classify_decision_action(current_holding: int, target_shares: int) -> str | None:
    """回傳 BUY/ADD/TRIM/SELL_ALL，或 None（股數沒變，該進 no_trade_decisions）。"""

    if current_holding == 0 and target_shares > 0:
        return BUY
    if current_holding > 0 and target_shares > current_holding:
        return ADD
    if current_holding > 0 and 0 < target_shares < current_holding:
        return TRIM
    if current_holding > 0 and target_shares == 0:
        return SELL_ALL
    return None


def _allocation_limit_for(code: str) -> float:
    return settings.TSMC_ALLOCATION_LIMIT if code == settings.TSMC_STOCK_CODE else settings.OTHER_STOCK_ALLOCATION_LIMIT


DECLARED_WEIGHT_DECIMALS = 8
# 宣告權重取目標張數區間的哪個位置：中點（+半張）給主辦方重算留最大緩衝；中點超過單股
# 上限時退到區間下緣附近（+0.01 張），避免宣告值看起來超限
DECLARED_WEIGHT_LOT_OFFSETS = (0.5, 0.01)


def official_target_shares(target_weight: float, nav: float, close: float) -> int:
    """指南 §⑥ 官方推導：floor(target_weight × 前日淨值 ÷ 前日收盤價 ÷ 1000) × 1000。"""

    return math.floor(target_weight * nav / close / settings.SHARES_PER_LOT) * settings.SHARES_PER_LOT


def declare_target_weight(code: str, target_shares: int, nav: float, close: float) -> float:
    """反推 D-Plan 要宣告的目標權重：代入官方公式剛好得到 target_shares。

    為什麼不直接宣告 Allocator 的 final_allocation：股數是 Allocator 用共用資金池
    （高價股至少分到 1 張）算出來的，不是 final_allocation 直接套公式的結果，加上
    原本只取 4 位小數，2026-10-12 練習 D-Plan 30 筆委託有 6 筆跟公式差 1 張（主辦方
    比對 ticker/side/shares）。反推出來的權重就是交易後這檔部位實際占淨值的比例，
    宣告跟委託行為一致。
    """

    if target_shares == 0:
        return 0.0
    exact_weight = target_shares * close / nav
    limit = _allocation_limit_for(code)
    reproducing: list[float] = []
    for lot_offset in DECLARED_WEIGHT_LOT_OFFSETS:
        weight = round((target_shares + lot_offset * settings.SHARES_PER_LOT) * close / nav, DECLARED_WEIGHT_DECIMALS)
        if official_target_shares(weight, nav, close) != target_shares:
            continue
        if weight <= limit or exact_weight > limit:
            return weight
        reproducing.append(weight)
    if reproducing:
        return reproducing[0]
    raise ValueError(f"{code}: 找不到能用官方公式還原 {target_shares} 股的權重（淨值 {nav}、收盤價 {close}）")


def build_decisions_and_no_trade(
    relevant_codes: list[str],
    allocation_plan: dict,
    inf_id_by_code: dict[str, str],
    market_data: dict,
    account_value: float,
) -> tuple[list[dict], list[dict], dict[str, str]]:
    """逐一比對 current_holding / target_shares 分成 decisions 或 no_trade_decisions。

    這一步本身就是覆蓋完整性檢查：relevant_codes 涵蓋所有目前持股 + 這次要
    買進的股票，每一檔一定會落在其中一邊，不會漏掉。
    """

    decisions: list[dict] = []
    no_trade_decisions: list[dict] = []
    decision_id_by_code: dict[str, str] = {}
    decision_counter = 1

    for code in relevant_codes:
        item = allocation_plan[code]
        current_holding = item["current_holding"]
        target_shares = item["target_shares"]
        action = classify_decision_action(current_holding, target_shares)
        inf_id = inf_id_by_code[code]

        if action is None:
            no_trade_decisions.append(
                {
                    "ticker": code,
                    "reason_refs": [inf_id],
                    "reason": _truncate(item.get("reasoning", "配置比例與目前持股一致，維持不動"), SHORT_TEXT_MAX_LENGTH),
                }
            )
            continue

        decision_id = f"D{decision_counter}"
        decision_counter += 1
        limit = _allocation_limit_for(code)
        target_weight = declare_target_weight(
            code, target_shares, account_value, market_data[code]["order_sizing_close"]
        )
        decisions.append(
            {
                "decision_id": decision_id,
                "ticker": code,
                "action": action,
                "target_weight": target_weight,
                "inference_refs": [inf_id],
                "risk_check": f"{target_weight:.2%} <= {limit:.0%} 上限",
            }
        )
        decision_id_by_code[code] = decision_id

    return decisions, no_trade_decisions, decision_id_by_code


# ---------------------------------------------------------------------------
# ⑥ orders
# ---------------------------------------------------------------------------


def build_orders(
    relevant_codes: list[str],
    allocation_plan: dict,
    market_data: dict,
    account_value: float,
    decision_id_by_code: dict[str, str],
    target_weight_by_decision: dict[str, float],
) -> list[dict]:
    orders = []
    for code in relevant_codes:
        decision_id = decision_id_by_code.get(code)
        if decision_id is None:
            continue  # 沒進 decisions（股數沒變）就不需要委託

        item = allocation_plan[code]
        shares_to_trade = item["shares_to_trade"]
        if shares_to_trade == 0:
            continue
        side = ORDER_BUY if shares_to_trade > 0 else ORDER_SELL

        order_sizing_close = market_data.get(code, {}).get("order_sizing_close")
        target_weight = target_weight_by_decision[decision_id]
        derivation_detail = (
            f"floor({target_weight} × {account_value:,.2f} ÷ {order_sizing_close} ÷ {settings.SHARES_PER_LOT}) "
            f"× {settings.SHARES_PER_LOT} = {item['target_shares']:,}；− 持有 {item['current_holding']:,} "
            f"= {shares_to_trade:+,}"
            if order_sizing_close is not None
            else "target_shares 公式所需的前一日收盤價缺失"
        )

        orders.append(
            {
                "ticker": code,
                "side": side,
                "shares": abs(shares_to_trade),
                "decision_ref": decision_id,
                "derivation_detail": _truncate(derivation_detail, SHORT_TEXT_MAX_LENGTH),
            }
        )
    return orders


# ---------------------------------------------------------------------------
# ⑦ agent_metadata
# ---------------------------------------------------------------------------

_CODE_VERSION_GLOB_DIRS = ["agents", "prompts"]
_CODE_VERSION_EXTRA_FILES = ["config/settings.py"]


def compute_code_version() -> str:
    """用會影響決策行為的檔案內容算 sha256 前 12 碼，當成 code_version。

    專案沒有 git repo，內容雜湊比手動維護版本號可靠：只要 agents/*.py、
    config/settings.py 或 prompts/*.txt 有任何改動（包含改參數、改
    prompt——指南明講這些都算「改版」），雜湊值就會自動跟著變，不用記得
    手動 bump 版本號。
    """

    hasher = hashlib.sha256()
    files: list[Path] = []
    for dir_name in _CODE_VERSION_GLOB_DIRS:
        dir_path = settings.PROJECT_ROOT / dir_name
        if dir_path.is_dir():
            files.extend(sorted(dir_path.glob("*.py")) + sorted(dir_path.glob("*.txt")))
    for rel_path in _CODE_VERSION_EXTRA_FILES:
        file_path = settings.PROJECT_ROOT / rel_path
        if file_path.is_file():
            files.append(file_path)

    for file_path in sorted(files):
        hasher.update(file_path.read_bytes())

    return f"sha256:{hasher.hexdigest()[:12]}"


def build_agent_metadata(run_started_at: str, run_completed_at: str) -> dict:
    return {
        "model_provider": "google",
        "model_version": settings.GEMINI_MODEL,
        "run_started_at": run_started_at,
        "run_completed_at": run_completed_at,
        "code_version": compute_code_version(),
    }


# ---------------------------------------------------------------------------
# 組裝 + 驗證 + 寫檔
# ---------------------------------------------------------------------------


def _relevant_codes(allocation_plan: dict) -> list[str]:
    """目前持股 + 這次要買進的股票，排序過確保 ID 產生順序穩定、方便對照。"""

    return sorted(
        code for code, item in allocation_plan.items() if item["current_holding"] > 0 or item["target_shares"] > 0
    )


def _price_basis_date(market_data: dict, date: str) -> str:
    """前日收盤價所屬的交易日；各股通常同一天，取最多股票共用的那天（停牌股可能更早）。"""

    sizing_dates = [
        indicators["order_sizing_date"]
        for indicators in market_data.values()
        if isinstance(indicators, dict) and indicators.get("order_sizing_date")
    ]
    if not sizing_dates:
        return date
    return max(set(sizing_dates), key=sizing_dates.count)


def _risk_off_adjusted_codes(final_state: dict, relevant_codes: list[str]) -> set[str]:
    """防禦模式啟動時被 Allocator 調降配置的半導體股——跟 agents/allocator.py
    apply_semiconductor_risk_off_adjustment() 用同一份產業對照（candidate_pool 的 sector）。"""

    if not final_state.get("semiconductor_risk_off", {}).get("active"):
        return set()
    sector_by_code = {c["code"]: c.get("sector") for c in final_state.get("candidate_pool", [])}
    return {code for code in relevant_codes if sector_by_code.get(code) == settings.SEMICONDUCTOR_SECTOR_NAME}


def build_dplan(final_state: dict, team_id: str, run_started_at: str) -> dict:
    date = final_state["date"]
    market_data = final_state["market_data"]
    market_condition = final_state["market_condition"]
    stock_details = final_state["stock_details"]
    signal_analysis = final_state["signal_analysis"]
    allocation_plan = final_state["allocation_plan"]
    allocation_summary = final_state["allocation_summary"]
    account_value = final_state["account_value"]
    semiconductor_risk_off = final_state.get("semiconductor_risk_off", {})
    active_etf_holdings = final_state.get("active_etf_holdings", {})
    layer2_scores = load_layer2_scores()

    relevant_codes = _relevant_codes(allocation_plan)
    sox_as_of_date = (
        semiconductor_risk_off.get("sox_as_of_date")
        if semiconductor_risk_off.get("sox_cumulative_return_pct") is not None
        else None
    )

    sources = build_sources(date, _price_basis_date(market_data, date), sox_as_of_date)
    observations, market_obs_id, sox_obs_id, obs_id_by_code, facts_by_code = build_observations(
        relevant_codes,
        market_condition,
        market_data,
        stock_details,
        active_etf_holdings,
        layer2_scores,
        semiconductor_risk_off,
    )
    market_view = build_market_view(
        market_condition, market_obs_id, allocation_summary, account_value, sox_obs_id, semiconductor_risk_off
    )
    inferences, inf_id_by_code = build_inferences(
        relevant_codes,
        stock_details,
        signal_analysis,
        market_obs_id,
        obs_id_by_code,
        facts_by_code,
        sox_obs_id,
        _risk_off_adjusted_codes(final_state, relevant_codes),
    )
    decisions, no_trade_decisions, decision_id_by_code = build_decisions_and_no_trade(
        relevant_codes, allocation_plan, inf_id_by_code, market_data, account_value
    )
    orders = build_orders(
        relevant_codes,
        allocation_plan,
        market_data,
        account_value,
        decision_id_by_code,
        {decision["decision_id"]: decision["target_weight"] for decision in decisions},
    )
    agent_metadata = build_agent_metadata(run_started_at, now_taipei_iso())

    return {
        "schema_version": settings.DPLAN_SCHEMA_VERSION,
        "doc_type": "D-Plan",
        "team_id": team_id,
        "trade_date": date,
        "sources": sources,
        "observations": observations,
        "market_view": market_view,
        "inferences": inferences,
        "decisions": decisions,
        "no_trade_decisions": no_trade_decisions,
        "orders": orders,
        "agent_metadata": agent_metadata,
    }


@lru_cache(maxsize=1)
def _official_schema_validator() -> Draft202012Validator:
    with open(settings.DPLAN_SCHEMA_PATH, encoding="utf-8") as f:
        schema = json.load(f)
    return Draft202012Validator(schema, format_checker=Draft202012Validator.FORMAT_CHECKER)


def check_official_schema(dplan: dict) -> list[str]:
    """用主辦方官方 schema 做結構層驗證，回傳每一條錯誤（含出錯欄位路徑）。"""

    validator = _official_schema_validator()
    errors = sorted(validator.iter_errors(dplan), key=lambda error: list(error.absolute_path))
    return [
        f"[schema] {'/'.join(str(part) for part in error.absolute_path) or '(root)'}：{error.message}"
        for error in errors
    ]


def check_orders_match_official_formula(
    dplan: dict, current_holdings: dict, market_data: dict, account_value: float
) -> list[str]:
    """指南 §⑥：委託必須等於官方推導（主辦方比對 ticker／side／shares）。逐筆決策重算一次。"""

    problems: list[str] = []
    orders_by_decision = {order["decision_ref"]: order for order in dplan["orders"]}
    for decision in dplan["decisions"]:
        code = decision["ticker"]
        close = market_data.get(code, {}).get("order_sizing_close")
        if not close:
            problems.append(f"decision {decision['decision_id']}（{code}）缺前日收盤價，無法用官方公式核對委託")
            continue
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        expected_delta = official_target_shares(decision["target_weight"], account_value, close) - current_shares
        order = orders_by_decision.get(decision["decision_id"])
        actual_delta = 0 if order is None else (order["shares"] if order["side"] == ORDER_BUY else -order["shares"])
        if actual_delta != expected_delta:
            problems.append(
                f"order {code} 委託 {actual_delta:+,} 股，官方公式推導應為 {expected_delta:+,} 股"
                f"（權重 {decision['target_weight']}、淨值 {account_value:,.2f}、收盤價 {close}）"
            )
    return problems


def validate_dplan(
    dplan: dict,
    current_holdings: dict,
    allocation_plan: dict,
    allocation_summary: dict,
    market_data: dict | None = None,
    account_value: float | None = None,
) -> None:
    """送出前的自我檢查，對應指南「提交前自我檢查」裡機械可查的項目。

    第一步先跑官方 schema（結構層），再做 schema 表達不了的語意檢查。
    全部檢查完才一次丟出，不是抓到第一個問題就停，這樣每次修正能看到全貌。
    有問題就丟 DPlanValidationError，呼叫端（main.py）不應該把沒過檢查的
    檔案寫到硬碟。

    持股檔數/單股權重上限/現金比例這三項直接重用 agents/compliance_checker.py
    已經測過的判斷函式，不在這裡重寫一份——這裡的重點是「獨立覆核」：上游
    Compliance Checker 重試用完會降級成 FAIL_BUT_PROCEED（違規但放行進
    Meta Agent），那種情況下違規其實還在，D-Plan 產生器不能因為上游已經
    「處理過」就假設沒事，一定要在送出前自己再檢查一次官方硬規則。
    """

    problems: list[str] = check_official_schema(dplan)

    cash_lo, cash_hi = dplan["market_view"]["posture"]["target_cash_pct_range"]
    if cash_lo > cash_hi:
        problems.append(f"market_view.posture.target_cash_pct_range 下界大於上界：[{cash_lo}, {cash_hi}]")

    stock_count_check = check_stock_count(allocation_plan)
    if stock_count_check["status"] != "PASS":
        problems.append(f"持股檔數不合規：{stock_count_check.get('message', stock_count_check)}")

    single_stock_check = check_single_stock_limit(allocation_plan)
    if single_stock_check["status"] != "PASS":
        problems.append(f"單股配置超過上限：{single_stock_check}")

    cash_ratio_check = check_cash_ratio(allocation_summary.get("cash_ratio", 0.0))
    if cash_ratio_check["status"] != "PASS":
        problems.append(f"現金比例不合規：{cash_ratio_check.get('message', cash_ratio_check)}")

    source_ids = {s["source_id"] for s in dplan["sources"]}
    obs_ids = {o["obs_id"] for o in dplan["observations"]}
    inf_ids = {i["inf_id"] for i in dplan["inferences"]}
    decision_ids = {d["decision_id"] for d in dplan["decisions"]}

    for obs in dplan["observations"]:
        for ref in obs["source_ref"]:
            if ref not in source_ids:
                problems.append(f"observation {obs['obs_id']} 引用不存在的 source {ref}")

    problems.extend(
        f"market_view 引用不存在的 observation {ref}"
        for ref in dplan["market_view"]["basis_refs"]
        if ref not in obs_ids
    )

    for inf in dplan["inferences"]:
        for ref in inf["premise_refs"]:
            if ref not in obs_ids:
                problems.append(f"inference {inf['inf_id']} 引用不存在的 observation {ref}")

    for decision in dplan["decisions"]:
        for ref in decision["inference_refs"]:
            if ref not in inf_ids:
                problems.append(f"decision {decision['decision_id']} 引用不存在的 inference {ref}")

    for no_trade in dplan["no_trade_decisions"]:
        for ref in no_trade["reason_refs"]:
            if ref not in inf_ids:
                problems.append(f"no_trade_decision {no_trade['ticker']} 引用不存在的 inference {ref}")

    for order in dplan["orders"]:
        if order["decision_ref"] not in decision_ids:
            problems.append(f"order {order['ticker']} 引用不存在的 decision {order['decision_ref']}")
        if order["shares"] % settings.SHARES_PER_LOT != 0:
            problems.append(f"order {order['ticker']} 股數 {order['shares']} 不是 {settings.SHARES_PER_LOT} 的倍數")

    # 覆蓋完整性：每檔目前持股要出現在 decisions 或 no_trade_decisions 恰好一次
    decision_tickers = [d["ticker"] for d in dplan["decisions"]]
    no_trade_tickers = [n["ticker"] for n in dplan["no_trade_decisions"]]
    covered = set(decision_tickers) | set(no_trade_tickers)
    duplicated = (set(decision_tickers) & set(no_trade_tickers))
    if duplicated:
        problems.append(f"以下股票同時出現在 decisions 跟 no_trade_decisions：{sorted(duplicated)}")
    missing = set(current_holdings) - covered
    if missing:
        problems.append(f"以下目前持股沒有出現在 decisions 或 no_trade_decisions：{sorted(missing)}")

    if market_data is not None and account_value:
        problems.extend(check_orders_match_official_formula(dplan, current_holdings, market_data, account_value))

    # 超賣檢查（指南 §⑥：賣出股數不得超過實際持有；資料包 void_reasons 有 oversell＝整批作廢）。
    # 上限用 trade_date 對應的資料包庫存（utils/holdings_reconciliation.py），
    # 還沒匯入資料包時退回用自己的帳本。
    official_holdings = fetch_official_holdings(dplan["trade_date"])
    holdings_shares = (
        {code: shares for code, shares in official_holdings.items()}
        if official_holdings is not None
        else {code: h.get("shares", 0) for code, h in current_holdings.items()}
    )
    for order in dplan["orders"]:
        if order["side"] != ORDER_SELL:
            continue
        held = holdings_shares.get(order["ticker"], 0)
        if order["shares"] > held:
            problems.append(
                f"order {order['ticker']} 賣出 {order['shares']} 股，超過持有 {held} 股（C13 超賣，整份會被拒收）"
            )

    if problems:
        raise DPlanValidationError("D-Plan 驗證失敗，共 " + str(len(problems)) + " 項：\n" + "\n".join(problems))


def write_dplan(dplan: dict) -> Path:
    """寫到 reports/D-Plan_<team_id>_<trade_date>.json（指南規定的檔名規約）。"""

    if not dplan["team_id"]:
        raise DPlanValidationError("team_id 是空的，請在 .env 設定 TEAM_ID 後再產生 D-Plan")

    settings.REPORTS_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.REPORTS_DIR / f"D-Plan_{dplan['team_id']}_{dplan['trade_date']}.json"
    path.write_text(json.dumps(dplan, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
