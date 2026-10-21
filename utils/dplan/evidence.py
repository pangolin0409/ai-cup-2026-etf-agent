"""
D-Plan 的事實層：sources（資料出處）與 observations（觀察）。

不做什麼：不下判斷；「這些事實對該股的意義」屬於推論（reasoning.py）。
上游：builder.build_dplan()。下游：observation 的 obs_id 給推論、大盤研判引用。
不變量：source_id 流水號不跳號；values 只放數字（官方 schema 規定）。
"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from config import settings
from utils.data import tpex_data, twse_data
from utils.data.active_etf import calculate_crowdedness
from utils.dplan.common import TAIPEI_TZ, DPlanInputs, describe_sox_defense_state, _iso_at_taipei, _to_iso, _truncate, now_taipei_iso
from utils.data.market_data import ORDER_SIZING_SOURCE_TPEX, ORDER_SIZING_SOURCE_TWSE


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


def _append_layer3_sources(sources: list[dict], layer3_entries: dict[str, dict]) -> dict[str, str]:
    """Layer3 選股背景的出處：玉山展望報告（總經趨勢）＋當天用到的法說會文字稿，接在固定來源後面
    連續編號（指南：流水號不跳號）。回傳 {"macro_report": S?, 代號: 該檔文字稿 S?}。"""

    source_ids: dict[str, str] = {}

    def next_id() -> str:
        return f"S{len(sources) + 1}"

    if any(entry["macro_tailwind_flags"] or entry["macro_risk_flags"] for entry in layer3_entries.values()):
        source_ids["macro_report"] = next_id()
        sources.append(
            {
                "source_id": source_ids["macro_report"],
                "authority": "fininst",
                "name": settings.MACRO_OUTLOOK_REPORT_NAME,
                "url": settings.MACRO_OUTLOOK_REPORT_URL,
                "content_as_of": _iso_at_taipei(settings.MACRO_OUTLOOK_REPORT_DATE, "00:00:00"),
                "published_at": _iso_at_taipei(settings.MACRO_OUTLOOK_REPORT_DATE, "00:00:00"),
            }
        )
    for code in sorted(layer3_entries):
        transcript = layer3_entries[code].get("transcript")
        if not transcript:
            continue
        source_ids[code] = next_id()
        sources.append(
            {
                "source_id": source_ids[code],
                "authority": "media",
                "name": f"富果 {code} {layer3_entries[code].get('name', '')} 法說會文字稿",
                "url": transcript["url"],
                "content_as_of": _iso_at_taipei(transcript["date"], "00:00:00"),
            }
        )
    return source_ids


def _fetched_source(source_id: str, authority: str, name: str, url: str, content_as_of: str) -> dict:
    """本次執行時抓取的來源；fetched_at 是組 D-Plan 的當下。"""

    return {
        "source_id": source_id,
        "authority": authority,
        "name": name,
        "url": url,
        "content_as_of": content_as_of,
        "fetched_at": now_taipei_iso(),
    }


def build_sources(date: str, price_basis_date: str, sox_as_of_date: str | None) -> list[dict]:
    """列出這次 pipeline 實際用到的資料源，S1~S6 順序固定，對應到後面
    observations 的 source_ref。S6（^SOX）只有抓得到美股資料時才列。

    price_basis_date 是前日收盤價（委託股數公式用的價格）所屬的交易日，
    S1/S2/S5 的 content_as_of 都是這天收盤——T 開盤前寫 D-Plan 時，資料
    描述的是 T-1，不是 T。

    S3 填 vendor：Fundmeow 是彙整網站不是投信本身，指南「看內容性質」，數字資料表屬 vendor。
    S4 是 Layer2 多因子評分，observation 的主要佐證數字（layer2_score_pct）出自這裡。
    """

    price_close_as_of = _iso_at_taipei(price_basis_date)
    etf_as_of = _iso_at_taipei(_read_active_etf_as_of_date() or date, "00:00:00")
    layer2_name = (
        "內部多因子評分（自產資料：以 TWSE/TPEx 月營收、三大法人買賣超與 yfinance 價量，"
        f"依 {LAYER2_CODE_PATH} 計算動能／法人籌碼／營收加速度，輸出 stock_selection/output/layer2_candidates.csv）"
    )
    sources = [
        _fetched_source("S1", "twse", "TWSE 每日收盤行情（上市個股前日收盤價，委託股數公式用）",
                        twse_data.TWSE_DAILY_CLOSE_ALL_URL, price_close_as_of),
        _fetched_source(YFINANCE_SOURCE_ID, "vendor", "Yahoo Finance 個股與大盤代理（0050）歷史 OHLC，供均線/KD/布林通道使用",
                        "https://finance.yahoo.com", price_close_as_of),
        _fetched_source(ACTIVE_ETF_SOURCE_ID, "vendor",
                        "主動型 ETF 前 N 大持股權重（Fundmeow 彙整之公開資料，每日由 update_active_etf_holdings.py 抓取）",
                        settings.ACTIVE_ETF_HOLDINGS_SOURCE_URL, etf_as_of),
        _fetched_source(LAYER2_SOURCE_ID, "other", layer2_name, f"{settings.PROJECT_REPO_BLOB_URL}/{LAYER2_CODE_PATH}",
                        _file_mtime_iso(settings.LAYER2_CANDIDATES_PATH)),
        _fetched_source("S5", "tpex", "TPEx 上櫃股票每日收盤行情（上櫃個股前日收盤價，委託股數公式用）",
                        tpex_data.TPEX_DAILY_CLOSE_QUOTES_URL, price_close_as_of),
    ]
    if sox_as_of_date:
        sources.append(
            _fetched_source(SOX_SOURCE_ID, "vendor", "Yahoo Finance 費城半導體指數（^SOX）日收盤，供半導體 risk-off 防禦訊號使用",
                            SOX_QUOTE_URL, _us_close_in_taipei_iso(sox_as_of_date))
        )
    return sources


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
    """0050 是前一交易日（D-Plan 在 T 日開盤前寫）的漲跌，照實寫資料日期；抓不到就寫未取得。"""

    change_pct = market_condition.get("index_change_pct", 0.0)
    if market_condition.get("index_data_available", True):
        as_of_date = market_condition.get("index_as_of_date")
        date_text = f"（{as_of_date}）" if as_of_date else ""
        volatility = "波動偏高" if market_condition.get("volatility_level") == "HIGH" else "波動正常"
        statement = (
            f"大盤代理（0050）前一交易日{date_text}漲跌 {change_pct:+.2%}，{volatility}"
            + ("，達大跌日標準" if market_condition.get("is_large_decline") else "")
        )
        values = _numeric_values({"index_change_pct": change_pct})
    else:
        statement = "大盤代理（0050）前一交易日資料未取得，以漲跌 0% 處理"
        values = {}
    return {
        "obs_id": obs_id,
        "source_ref": ["S2"],
        "topic": "tw_market",
        "statement": statement,
        "values": values,
    }


def _build_sox_observation(obs_id: str, semiconductor_risk_off: dict) -> dict | None:
    """^SOX 近 N 日累積報酬與半導體防禦模式狀態；抓不到美股資料時回傳 None（不列這筆）。"""

    cumulative_return_pct = semiconductor_risk_off.get("sox_cumulative_return_pct")
    if cumulative_return_pct is None:
        return None
    threshold_pct = settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT
    defense_state = describe_sox_defense_state(semiconductor_risk_off)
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
    資料源重算，擁擠度重用 utils/data/active_etf.py 的公式。

    主要佐證數字用 layer2_score_pct：它出自 Layer1-3 的候選股評分，跟選股依據一致。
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
            f"多因子評分{facts['layer2_score_pct']:.1f}%"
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


MAX_EARNINGS_HIGHLIGHTS_IN_OBSERVATION = 2


def _build_layer3_observation(obs_id: str, code: str, entry: dict, layer3_source_ids: dict[str, str]) -> dict | None:
    """法說會重點（事實）＋展望報告列出的產業趨勢（事實）；判斷「這些對該股的意義」屬推論，不放這裡。"""

    parts, source_ref = [], []
    highlights = entry.get("earnings_call_highlights") or []
    if highlights and code in layer3_source_ids:
        transcript_date = entry["transcript"]["date"]
        parts.append(f"{code} {entry.get('name', '')} 法說會（{transcript_date}）：" + "；".join(highlights[:MAX_EARNINGS_HIGHLIGHTS_IN_OBSERVATION]))
        source_ref.append(layer3_source_ids[code])
    trends = (entry.get("macro_tailwind_flags") or []) + (entry.get("macro_risk_flags") or [])
    if trends and "macro_report" in layer3_source_ids:
        parts.append("玉山 2026Q4 展望報告列出的相關趨勢：" + "、".join(trends))
        source_ref.append(layer3_source_ids["macro_report"])
    if not parts:
        return None
    return {
        "obs_id": obs_id,
        "source_ref": source_ref,
        "topic": "earnings_call",
        "statement": _truncate("。".join(parts), 500),
        "values": {
            "earnings_call_highlight_count": len(highlights),
            "macro_trend_count": len(trends),
        },
    }


@dataclass(frozen=True)
class ObservationIndex:
    """observations 與推論要引用的 obs_id。

    sox_obs_id：抓不到 ^SOX 資料時是 None（不列這筆，也不列 S6 來源）。
    facts_by_code：重算過的個股事實，推論也用同一份，兩邊不會各自假設。
    layer3_obs_id_by_code：有 Layer3 選股背景（法說會／展望報告）的股票才有。
    """

    observations: list[dict]
    market_obs_id: str
    sox_obs_id: str | None
    obs_id_by_code: dict[str, str]
    facts_by_code: dict[str, dict]
    layer3_obs_id_by_code: dict[str, str]


def _next_obs_id(observations: list[dict]) -> str:
    return f"O{len(observations) + 1}"


def _append_stock_observations(observations: list[dict], inputs: DPlanInputs) -> tuple[dict[str, str], dict[str, dict]]:
    """每檔股票一筆；只有本週有評分的股票才算 facts。回傳 (obs_id_by_code, facts_by_code)。"""

    obs_id_by_code: dict[str, str] = {}
    facts_by_code: dict[str, dict] = {}
    for code in inputs.relevant_codes:
        indicators = inputs.market_data.get(code, {})
        stock_detail = inputs.stock_details.get(code)
        has_scoring = stock_detail is not None and stock_detail.get("signal_strength") != "excluded"
        facts = (
            _compute_stock_facts(code, indicators, inputs.active_etf_holdings, inputs.layer2_scores)
            if has_scoring
            else {}
        )
        facts_by_code[code] = facts
        obs_id_by_code[code] = _next_obs_id(observations)
        observations.append(_build_stock_observation(obs_id_by_code[code], code, indicators, has_scoring, facts))
    return obs_id_by_code, facts_by_code


def _append_layer3_observations(
    observations: list[dict], inputs: DPlanInputs, layer3_source_ids: dict[str, str]
) -> dict[str, str]:
    layer3_obs_id_by_code: dict[str, str] = {}
    for code in inputs.relevant_codes:
        entry = inputs.layer3_entries.get(code)
        layer3_observation = (
            _build_layer3_observation(_next_obs_id(observations), code, entry, layer3_source_ids) if entry else None
        )
        if layer3_observation:
            observations.append(layer3_observation)
            layer3_obs_id_by_code[code] = layer3_observation["obs_id"]
    return layer3_obs_id_by_code


def build_observations(inputs: DPlanInputs, layer3_source_ids: dict[str, str]) -> ObservationIndex:
    """依序：大盤 → ^SOX（有資料才列）→ 每檔股票 → Layer3 選股背景；obs_id 連續編號。"""

    observations = [_build_market_observation("O1", inputs.market_condition)]
    sox_observation = _build_sox_observation(_next_obs_id(observations), inputs.semiconductor_risk_off)
    if sox_observation is not None:
        observations.append(sox_observation)
    obs_id_by_code, facts_by_code = _append_stock_observations(observations, inputs)
    layer3_obs_id_by_code = _append_layer3_observations(observations, inputs, layer3_source_ids)
    return ObservationIndex(
        observations=observations,
        market_obs_id="O1",
        sox_obs_id=sox_observation["obs_id"] if sox_observation else None,
        obs_id_by_code=obs_id_by_code,
        facts_by_code=facts_by_code,
        layer3_obs_id_by_code=layer3_obs_id_by_code,
    )
