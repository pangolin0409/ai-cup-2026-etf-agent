"""
Strategist Agent - 根據技術面規則生成買賣信號

硬停損（strategist.txt 類型 1）spec 明講「必須執行，不容商量」，所以這支股票
的 SELL 決定永遠由 code 直接下、不經過 LLM，LLM 完全沒有否決權。除此之外的
股票（要不要 BUY / HOLD / SELL、要不要因為訊號不穩定而觀望），把算好的技術
指標和候選 SELL 類型當參考資料交給 LLM 判斷、寫理由；LLM 不可用或輸出沒過
schema 驗證時，退回 generate_signal_for_stock() 這個純規則版本。
"""

import json

from config import settings
from agents.base_agent import BaseAgent
from utils.gemini_client import GeminiClient
from utils.prompt_loader import load_prompt_text
from utils.state_manager import PipelineState
from utils.validator import validate_strategist_llm_output

BUY, HOLD, SELL = "BUY", "HOLD", "SELL"

HARD_STOP_LOSS = "HARD_STOP_LOSS"
OVERBOUGHT = "OVERBOUGHT"
TREND_REVERSE = "TREND_REVERSE"

STRATEGIST_PROMPT_PATH = settings.PROMPTS_DIR / "strategist.txt"


def evaluate_buy_conditions(indicators: dict) -> dict:
    """買入條件（3 個全滿足才生成 BUY）。"""

    return {
        "golden_cross_strong": indicators["MA20"] > indicators["MA60"] * settings.MA_GOLDEN_CROSS_STRONG_RATIO,
        "bullish_momentum": indicators["K"] > indicators["D"],
        "not_overbought": indicators["K"] < indicators["K_90_percentile"],
    }


def evaluate_hard_stop_loss(pnl_pct: float) -> dict | None:
    """類型 1 - 硬停損：跌幅 > -5% 賣 50%，跌幅 > -7% 全賣。必須執行，不受大跌日特殊處理影響，也不經過 LLM。"""

    if pnl_pct <= settings.HARD_STOP_LOSS_FULL_TRIGGER_PCT:
        return {"execution": "SELL_100_PERCENT", "sell_amount": 1.0, "confidence": 0.95}
    if pnl_pct <= settings.HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT:
        return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.95}
    return None


def evaluate_overbought_sell(indicators: dict, is_held: bool) -> dict | None:
    """類型 2 - 超買賣出：需已持股，K > 90分位線，賣 50%。"""

    if is_held and indicators["K"] > indicators["K_90_percentile"]:
        return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.70}
    return None


def evaluate_trend_reverse_sell(indicators: dict, is_held: bool) -> dict | None:
    """類型 3 - 趨勢反轉：MA 死叉先賣 50%，若 K 也死叉再賣 50%（等於全賣）。"""

    if not is_held:
        return None
    ma_dead_cross = indicators["MA20"] < indicators["MA60"]
    if not ma_dead_cross:
        return None
    kd_also_reversed = indicators["K"] < indicators["D"]
    if kd_also_reversed:
        return {"execution": "SELL_100_PERCENT", "sell_amount": 1.0, "confidence": 0.65}
    return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.60}


def classify_buy_confidence(buy_conditions: dict) -> float:
    """信號強度評分：依滿足的條件數映射到信心度區間（規則版 fallback 用）。"""

    conditions_met_count = sum(buy_conditions.values())
    return {3: 0.90, 2: 0.65, 1: 0.45, 0: 0.20}[conditions_met_count]


def build_stock_features(
    code: str, indicators: dict, holding: dict | None, is_large_decline_day: bool
) -> dict:
    """算數步驟：幫一支股票算出 LLM 判斷所需的所有數字依據（不含最終決策）。"""

    is_held = holding is not None
    holding_days = holding["holding_days"] if holding else 0
    pnl_pct = 0.0
    if holding and holding["avg_cost"]:
        # order_sizing_close（前一日收盤價）：寫D-Plan當下（T-1晚上）能看到的最新價格，
        # 不能用 close（date當天自己的收盤價）——那個要等date收盤後才存在，寫決策的
        # 當下用不到，見 utils/market_data.py 的欄位說明。
        pnl_pct = (indicators["order_sizing_close"] - holding["avg_cost"]) / holding["avg_cost"]

    buy_conditions = evaluate_buy_conditions(indicators)
    overbought_candidate = evaluate_overbought_sell(indicators, is_held) if not is_large_decline_day else None
    trend_reverse_candidate = evaluate_trend_reverse_sell(indicators, is_held) if not is_large_decline_day else None

    return {
        "indicators": indicators,
        "is_held": is_held,
        "holding_days": holding_days,
        "pnl_pct": round(pnl_pct, 4),
        "buy_conditions": buy_conditions,
        "buy_conditions_met_count": sum(buy_conditions.values()),
        "overbought_sell_candidate": overbought_candidate,
        "trend_reverse_sell_candidate": trend_reverse_candidate,
    }


def _describe_conditions(indicators: dict, conditions: dict, met: bool) -> list[str]:
    labels = {
        "golden_cross_strong": f"MA20 ({indicators['MA20']}) > MA60 ({indicators['MA60']}) x 1.01",
        "bullish_momentum": f"K ({indicators['K']}) > D ({indicators['D']})",
        "not_overbought": f"K ({indicators['K']}) < 90分位 ({indicators['K_90_percentile']})",
    }
    return [f"{labels[name]} {'✓' if met else '✗'}" for name, value in conditions.items() if value == met]


def generate_signal_by_rules(code: str, features: dict) -> dict:
    """規則版 fallback：純粹依照【核心規則】決定 action（不含硬停損，那個在呼叫端已經處理）。"""

    indicators = features["indicators"]
    holding_days = features["holding_days"]
    is_held = features["is_held"]
    holding_status = f"HELD_{holding_days}_DAYS" if is_held else "NOT_HELD"

    if features["overbought_sell_candidate"]:
        execution = features["overbought_sell_candidate"]
        return _build_sell_result(holding_status, holding_days, OVERBOUGHT, execution, features["pnl_pct"], "（規則版）K 值超買且已持股")

    if features["trend_reverse_sell_candidate"]:
        execution = features["trend_reverse_sell_candidate"]
        return _build_sell_result(holding_status, holding_days, TREND_REVERSE, execution, features["pnl_pct"], "（規則版）MA 死叉趨勢反轉")

    buy_conditions = features["buy_conditions"]
    confidence = classify_buy_confidence(buy_conditions)
    if all(buy_conditions.values()):
        action = BUY
        reasoning = f"（規則版）三項買入條件皆滿足，信心度 {confidence:.2f}"
    else:
        action = HOLD
        reasoning = f"（規則版）未同時滿足買入條件，維持觀望，信心度 {confidence:.2f}"

    return {
        "action": action,
        "confidence": confidence,
        "holding_status": holding_status,
        "holding_days": holding_days,
        "conditions_met": _describe_conditions(indicators, buy_conditions, met=True),
        "conditions_missing": _describe_conditions(indicators, buy_conditions, met=False),
        "reasoning": reasoning,
        "risk_notes": "無特別風險",
    }


def _build_sell_result(holding_status: str, holding_days: int, sell_type: str, execution: dict, pnl_pct: float, reasoning: str) -> dict:
    return {
        "action": SELL,
        "confidence": execution["confidence"],
        "holding_status": holding_status,
        "holding_days": holding_days,
        "sell_type": sell_type,
        "execution": execution["execution"],
        "position_action": {
            "sell_amount": execution["sell_amount"],
            "hold_amount": round(1 - execution["sell_amount"], 2),
        },
        "pnl_pct": round(pnl_pct, 4),
        "reasoning": reasoning,
        "risk_notes": "停損/反轉訊號，優先處理",
    }


def _sell_amount_from_execution(execution: str) -> float:
    """把 execution 標籤換算成 sell_amount 比例——這是唯一解的算術，交給 code。"""

    if execution == "SELL_100_PERCENT":
        return 1.0
    if execution == "SELL_50_PERCENT":
        return settings.SELL_HALF_POSITION_RATIO
    return settings.SELL_HALF_POSITION_RATIO  # 無法辨識的標籤，保守處理成只減碼一半，不整個賣光


def _ensure_position_action(signal: dict) -> dict:
    """圍籬：LLM 只會照 prompts/strategist.txt 給 execution 字串標籤（例如
    "SELL_50_PERCENT"），不會自己再算出 Allocator 真正要用的
    position_action.sell_amount——這是刻意設計成這樣（LLM 選標籤即可，換算
    是唯一解，不該也不用讓 LLM 重算一次徒增出錯機會），但漏了補上這一步，
    導致 apply_signal_adjustment() 讀 position_action 直接 KeyError 崩潰。
    規則版 fallback 的 _build_sell_result() 已經內建這個欄位，這裡對它是 no-op。
    """

    if signal.get("action") != SELL:
        return signal
    if "sell_amount" in signal.get("position_action", {}):
        return signal
    sell_amount = _sell_amount_from_execution(signal.get("execution", ""))
    signal = dict(signal)
    signal["position_action"] = {"sell_amount": sell_amount, "hold_amount": round(1 - sell_amount, 2)}
    return signal


def build_strategist_prompt(stock_features: dict, market_condition: dict) -> str:
    base_prompt = load_prompt_text(str(STRATEGIST_PROMPT_PATH))
    context = {"stocks": stock_features, "market_condition": market_condition}
    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】（硬停損已由系統直接執行，不在這份清單內，不用你判斷）\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        "請針對 stocks 裡的每一支股票，輸出 signal_analysis（每檔都要有 action / confidence / "
        "holding_status / holding_days / reasoning），格式比照【輸出 JSON】範例。"
    )


def _build_market_summary(signal_analysis: dict, is_large_decline_day: bool, index_change_pct: float) -> dict:
    buy_count = sum(1 for s in signal_analysis.values() if s["action"] == BUY)
    sell_count = sum(1 for s in signal_analysis.values() if s["action"] == SELL)
    hold_count = len(signal_analysis) - buy_count - sell_count
    return {
        "total_stocks": len(signal_analysis),
        "buy_count": buy_count,
        "hold_count": hold_count,
        "sell_count": sell_count,
        "market_condition": "LARGE_DECLINE" if is_large_decline_day else "NORMAL",
        "large_decline_alert": is_large_decline_day,
        "summary": (
            f"今日 BUY {buy_count} 支、HOLD {hold_count} 支、SELL {sell_count} 支"
            f"（大盤 {index_change_pct:+.1%}）。"
        ),
    }


class StrategistAgent(BaseAgent):
    name = "strategist"

    def __init__(self, gemini_client: GeminiClient | None = None) -> None:
        self.gemini_client = gemini_client or GeminiClient()

    def run(self, state: PipelineState) -> dict:
        market_data = state["market_data"]
        current_holdings = state["current_holdings"]
        market_condition = state["market_condition"]
        is_large_decline_day = market_condition.get("is_large_decline", False)

        forced_decisions: dict[str, dict] = {}
        stock_features: dict[str, dict] = {}

        # 不能只處理今天 Selector 選中的股票：現在持有、但今天沒被選中的股票
        # （例如技術面轉差被刷掉）一樣需要出場判斷，否則會變成永遠賣不掉的孤兒部位。
        codes_needing_signal = set(state["selected_stocks"]) | set(current_holdings.keys())

        for code in codes_needing_signal:
            indicators = market_data.get(code)
            if not indicators:
                continue
            holding = current_holdings.get(code)
            features = build_stock_features(code, indicators, holding, is_large_decline_day)

            hard_stop = evaluate_hard_stop_loss(features["pnl_pct"]) if features["is_held"] else None
            if hard_stop:
                holding_status = f"HELD_{features['holding_days']}_DAYS"
                forced_decisions[code] = _build_sell_result(
                    holding_status, features["holding_days"], HARD_STOP_LOSS, hard_stop, features["pnl_pct"],
                    f"硬停損強制執行，損益 {features['pnl_pct']:+.1%}（系統規則，不經過 LLM 判斷）",
                )
            else:
                stock_features[code] = features

        decision_sources = dict(state.get("decision_sources", {}))

        if stock_features:
            prompt = build_strategist_prompt(stock_features, market_condition)
            fallback_fn = lambda: {  # noqa: E731
                "signal_analysis": {
                    code: generate_signal_by_rules(code, features)
                    for code, features in stock_features.items()
                }
            }
            schema_validator = lambda result: validate_strategist_llm_output(  # noqa: E731
                result, set(stock_features.keys())
            )
            result, source = self.gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)
            decision_sources["strategist"] = source
            llm_or_fallback_signals = result["signal_analysis"]
        else:
            llm_or_fallback_signals = {}
            decision_sources["strategist"] = "no_stocks_to_decide"

        signal_analysis = {
            code: _ensure_position_action(signal)
            for code, signal in {**forced_decisions, **llm_or_fallback_signals}.items()
        }

        market_summary = _build_market_summary(
            signal_analysis, is_large_decline_day, market_condition.get("index_change_pct", 0.0)
        )

        return {
            "signal_analysis": signal_analysis,
            "market_summary": market_summary,
            "decision_sources": decision_sources,
        }
