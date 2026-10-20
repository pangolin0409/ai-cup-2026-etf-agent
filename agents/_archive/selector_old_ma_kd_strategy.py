"""
【已封存 2026-09-24】舊版 Selector 選股策略本體——MA20/MA60/KD 技術面評分 +
6年歷史報酬率排序（方案A），已被 stock_selection/ 的 Layer1→2→3 篩選管線
取代（基本面硬濾網 + 動能/法人籌碼/營收加速度多因子打分 + 總經旗標/法說會
AI判斷），新版 Selector 見 agents/selector.py。

保留這份檔案是為了留紀錄，不是還在使用中；不會被任何 import 引用到（新版
agents/selector.py 只留了幾個仍被 utils/dplan_writer.py、agents/allocator.py
依賴的通用工具函數：calculate_selection_score、calculate_crowdedness、
is_excluded_by_crowdedness、is_excluded_by_avoidance_rules、
calculate_credibility_weighted_return，這幾個函數的「現役」版本以
agents/selector.py 那份為準，這裡是直接從那邊 import，不重複定義，避免
兩份公式分岔）。

原始模組文件（封存前的最後一版）：

方案 A（報酬優先策略，2026-09-20 定案）：比賽用扣完手續費/證交稅的最終 NAV
排名，不是風險調整後報酬，競賽硬規則已經強制分散，所以選股排序主力改成
「可信度加權後的歷史報酬率」（historical_return，見
calculate_credibility_weighted_return()），今天的技術訊號強弱降級成同分時
的次要排序依據，不再是入選門檻（原本 strong/medium 才有資格的硬性分層已移
除）。超買／近期連續下跌（is_excluded_by_avoidance_rules）、以及跟主動型
ETF 前十大重疊過高（is_excluded_by_crowdedness）這兩種才是真正的硬性排除。
"""

import json

from config import settings
from agents.base_agent import BaseAgent
from agents.selector import (
    calculate_credibility_weighted_return,
    calculate_selection_score,
    is_excluded_by_avoidance_rules,
)
from utils.data.active_etf import calculate_crowdedness
from utils.llm.gemini_client import GeminiClient
from utils.llm.prompt_loader import load_prompt_text
from utils.runtime.state_manager import PipelineState
from utils.llm.validator import validate_selector_llm_output

STRONG = "strong"
MEDIUM = "medium"
WEAK = "weak"

SELECTOR_PROMPT_PATH = settings.PROMPTS_DIR / "selector.txt"


def is_excluded_by_crowdedness(crowdedness: dict) -> bool:
    """Active Share 硬性風控：跟主動型 ETF 前十大重疊過高的股票直接排除。

    【封存說明】這個判斷後來（2026-09-25）被拔掉了，見
    agents/_archive/selector_old_ma_kd_strategy.py 開頭的封存說明——現役版
    agents/selector.py 已經不export這個函數，這裡為了讓封存的舊策略邏輯還能
    完整重現，直接內聯定義一份，不依賴現役模組的匯出介面。
    """

    return crowdedness["is_crowded"]


def classify_signal_strength(ma20: float, ma60: float, k: float, d: float, k_90_percentile: float) -> str:
    """第 1/2 優先級判斷：強勢信號 vs 中等信號 vs 兩者皆非。"""

    bullish_momentum = k > d
    not_overbought = k < k_90_percentile

    golden_cross_strong = ma20 > ma60 * settings.MA_GOLDEN_CROSS_STRONG_RATIO
    if golden_cross_strong and bullish_momentum and not_overbought:
        return STRONG

    golden_cross_normal = ma20 > ma60 * settings.MA_GOLDEN_CROSS_NORMAL_RATIO
    if golden_cross_normal and bullish_momentum:
        return MEDIUM

    return WEAK


def build_scored_candidates(
    market_data: dict, candidate_pool: list[dict], active_etf_holdings: dict, historical_return: dict
) -> dict[str, dict]:
    """算數步驟：幫每支候選股打分、算可信度加權報酬率，並標記硬性排除。

    這份評分表同時是 LLM 的參考資料，也是規則版 fallback 的輸入。
    """

    scored_candidates: dict[str, dict] = {}
    for candidate in candidate_pool:
        code = candidate["code"]
        indicators = market_data.get(code)
        if not indicators:
            continue  # 沒有技術面數據的候選股，直接跳過（記錄在呼叫端的 errors）

        crowdedness = calculate_crowdedness(code, active_etf_holdings)

        avoidance_excluded, avoidance_reason = is_excluded_by_avoidance_rules(indicators)
        crowdedness_excluded = is_excluded_by_crowdedness(crowdedness)
        if avoidance_excluded or crowdedness_excluded:
            exclude_reason = avoidance_reason if avoidance_excluded else (
                f"跟主動型ETF重疊過高（{crowdedness['etf_count']}/{len(active_etf_holdings)} 檔前十大都有它）"
            )
            scored_candidates[code] = {
                "signal_strength": "excluded",
                "exclude_reason": exclude_reason,
                "sector": candidate.get("sector", "未分類"),
                "crowdedness": crowdedness,
            }
            continue

        strength = classify_signal_strength(
            indicators["MA20"], indicators["MA60"], indicators["K"], indicators["D"],
            indicators["K_90_percentile"],
        )
        score = calculate_selection_score(
            indicators["MA20"], indicators["MA60"], indicators["K"], indicators["D"]
        )
        return_record = historical_return.get(code, {})
        weighted_return = calculate_credibility_weighted_return(code, historical_return)
        scored_candidates[code] = {
            "ma20_ma60_ratio": round(indicators["MA20"] / indicators["MA60"], 4),
            "k_value": indicators["K"],
            "d_value": indicators["D"],
            "score": score,
            "signal_strength": strength,
            "sector": candidate.get("sector", "未分類"),
            "reason": _build_reason(strength, score, return_record, weighted_return),
            "crowdedness": crowdedness,
            "historical_return": return_record,
            "credibility_weighted_return": weighted_return,
        }
    return scored_candidates


_STRENGTH_RANK = {STRONG: 0, MEDIUM: 1, WEAK: 2}

# 舊版持倉保留名額上限，這個常數已經從 config/settings.py 移除（新版 Selector
# 改用完全不同的「持股公平評分」設計，見 agents/selector.py），這裡沿用
# is_excluded_by_crowdedness() 同樣的做法，留一份本地端的副本讓這份封存檔案
# 保持自我完整、不需要依賴已經被移除的即時設定。
_HELD_STOCKS_RESERVE_MAX = 5


def _selection_priority(scored_candidates: dict[str, dict], code: str) -> tuple[float, int]:
    """排序鍵（方案A）：可信度加權報酬率高的優先，同報酬率時今天技術面強的優先。"""

    detail = scored_candidates[code]
    return (-detail["credibility_weighted_return"], _STRENGTH_RANK.get(detail["signal_strength"], 3))


def select_stocks_by_rules(
    scored_candidates: dict[str, dict], candidate_codes: list[str], current_holdings: dict
) -> dict:
    """規則版 fallback：依 _selection_priority 排序，從非硬性排除的候選股選出 20-30 檔。"""

    eligible_codes = [c for c, d in scored_candidates.items() if d["signal_strength"] != "excluded"]
    ranked = sorted(eligible_codes, key=lambda c: _selection_priority(scored_candidates, c))

    selected: list[str] = ranked[: settings.SELECTOR_TARGET_MAX]

    # 持倉保留：目前持有、還沒被硬性排除的股票，優先卡住名額，減少不必要換股
    # 產生的交易成本（手續費 + 證交稅，見 settings.BROKERAGE_FEE_RATE）。
    held_codes = [code for code in current_holdings if code in candidate_codes]
    held_to_keep = [
        code for code in held_codes
        if code in scored_candidates and scored_candidates[code]["signal_strength"] != "excluded"
        and code not in selected
    ][:_HELD_STOCKS_RESERVE_MAX]
    for code in held_to_keep:
        if len(selected) < settings.SELECTOR_TARGET_MAX:
            selected.append(code)
        else:
            selected.sort(key=lambda c: _selection_priority(scored_candidates, c))
            selected[-1] = code  # 擠掉排序最後一名，換成持倉保留股

    if len(selected) < settings.SELECTOR_TARGET_MIN:
        remaining = [c for c in ranked if c not in selected]
        selected.extend(remaining[: settings.SELECTOR_TARGET_MIN - len(selected)])

    stock_details = {code: scored_candidates[code] for code in selected if code in scored_candidates}
    return {
        "selected_stocks": selected,
        "stock_details": stock_details,
        "selection_summary": _build_selection_summary(selected, stock_details),
        "risk_notes": "（規則版 fallback）未使用 LLM 判斷，僅依可信度加權報酬率排序選股。",
    }


def _build_reason(strength: str, score: float, return_record: dict, weighted_return: float) -> str:
    """方案A：入選理由以歷史報酬率為主，今天的技術面狀態只當附註（見選股邏輯）。"""

    strength_label = {STRONG: "強勢", MEDIUM: "中等", WEAK: "弱"}.get(strength, strength)
    trades = return_record.get("trades", 0)
    credibility = min(trades / settings.RETURN_CREDIBILITY_TRADES_FULL, 1.0)
    return (
        f"6年歷史報酬率 {return_record.get('return_pct', 0.0):.1f}%"
        f"（{trades}次交易，可信度 {credibility:.0%}，加權後 {weighted_return:.1f}%）；"
        f"今日技術面{strength_label}（得分 {score}）"
    )


def _build_selection_summary(selected: list, stock_details: dict) -> str:
    strong_count = sum(1 for d in stock_details.values() if d.get("signal_strength") == STRONG)
    medium_count = sum(1 for d in stock_details.values() if d.get("signal_strength") == MEDIUM)
    weak_count = len(selected) - strong_count - medium_count
    return (
        f"選出 {len(selected)} 檔（依可信度加權報酬率排序）：今日技術面強勢 {strong_count}、"
        f"中等 {medium_count}、弱 {max(weak_count, 0)}。"
    )


def build_selector_prompt(scored_candidates: dict, current_holdings: dict, data_errors: list) -> str:
    """組出實際送給 Gemini 的 prompt：base prompt + 這次的真實資料。"""

    base_prompt = load_prompt_text(str(SELECTOR_PROMPT_PATH))
    context = {
        "candidate_pool_with_scores": scored_candidates,
        "current_holdings": list(current_holdings.keys()),
        "data_errors": data_errors,
    }
    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        "請依照上面的規則與這份真實資料，輸出符合【輸出 JSON】格式的選股結果。"
        "selected_stocks 裡的每一檔都必須是 candidate_pool_with_scores 裡出現過的代碼。"
    )


class SelectorAgent(BaseAgent):
    name = "selector"

    def __init__(self, gemini_client: GeminiClient | None = None) -> None:
        self.gemini_client = gemini_client or GeminiClient()

    def run(self, state: PipelineState) -> dict:
        market_data = state["market_data"]
        candidate_pool = state["candidate_pool"]
        current_holdings = state["current_holdings"]
        active_etf_holdings = state.get("active_etf_holdings", {})
        historical_return = state.get("historical_return", {})
        candidate_codes = [c["code"] for c in candidate_pool]

        scored_candidates = build_scored_candidates(
            market_data, candidate_pool, active_etf_holdings, historical_return
        )
        data_errors = market_data.get("_errors", [])

        prompt = build_selector_prompt(scored_candidates, current_holdings, data_errors)
        fallback_fn = lambda: select_stocks_by_rules(  # noqa: E731
            scored_candidates, candidate_codes, current_holdings
        )
        schema_validator = lambda result: validate_selector_llm_output(  # noqa: E731
            result, set(candidate_codes)
        )

        result, source = self.gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)

        decision_sources = dict(state.get("decision_sources", {}))
        decision_sources["selector"] = source

        return {
            "selected_stocks": result["selected_stocks"],
            "stock_details": result["stock_details"],
            "selection_summary": result.get("selection_summary", ""),
            "risk_notes": result.get("risk_notes", _build_risk_notes(market_data)),
            "selector_attempt": state.get("selector_attempt", 0),
            "decision_sources": decision_sources,
        }


def _build_risk_notes(market_data: dict) -> str:
    errors = market_data.get("_errors", [])
    if errors:
        return f"有 {len(errors)} 檔候選股資料抓取失敗，已跳過：{errors[:3]}"
    return "候選股資料完整，無明顯資料風險。"
