"""
Risk Checker Agent - 評估配置風險並反饋調整建議

5 個風險維度的評分規則完全依照 prompts/risk_checker.txt 轉譯，
全部是確定性計算，不呼叫 LLM。
"""

from config import settings
from agents.base_agent import BaseAgent
from utils.runtime.state_manager import PipelineState

ACCEPT = "ACCEPT"
REJECT_NEED_ADJUSTMENT = "REJECT_NEED_ADJUSTMENT"
STILL_HIGH_BUT_ACCEPT = "STILL_HIGH_BUT_ACCEPT"


def score_single_stock_concentration(allocation_plan: dict) -> tuple[float, list[str]]:
    """維度 1：單支股票風險。"""

    score = 0.0
    warnings = []
    for code, item in allocation_plan.items():
        ratio = item["final_allocation"]
        if ratio > settings.SINGLE_STOCK_HIGH_RATIO:
            score += 2.0
            warnings.append(f"{code} 占比 {ratio:.1%}，單支最大風險點")
        elif ratio > settings.SINGLE_STOCK_WARN_RATIO:
            score += 1.0
            warnings.append(f"{code} 占比 {ratio:.1%}，集中度偏高")
    return score, warnings


def score_industry_concentration(allocation_plan: dict, stock_sectors: dict) -> tuple[float, list[str], dict]:
    """維度 2：產業集中度。"""

    industry_totals: dict[str, float] = {}
    for code, item in allocation_plan.items():
        sector = stock_sectors.get(code, "未分類")
        industry_totals[sector] = industry_totals.get(sector, 0.0) + item["final_allocation"]

    score = 0.0
    warnings = []
    for sector, ratio in industry_totals.items():
        if ratio > settings.INDUSTRY_HIGH_RATIO:
            score += 2.0
            warnings.append(f"{sector}股占 {ratio:.1%}，產業過度集中")
        elif ratio > settings.INDUSTRY_WARN_RATIO:
            score += 1.0
            warnings.append(f"{sector}股占 {ratio:.1%}，產業集中度偏高")
    return score, warnings, industry_totals


def score_position_structure(allocation_plan: dict) -> tuple[float, list[str]]:
    """維度 3：持股結構（檔數是否在 20-30、平均持股是否太小）。"""

    held = {code: item for code, item in allocation_plan.items() if item["target_shares"] > 0}
    count = len(held)
    score = 0.0
    warnings = []

    if not (settings.SELECTOR_TARGET_MIN <= count <= settings.SELECTOR_TARGET_MAX):
        score += 1.0
        warnings.append(f"持股 {count} 檔，不在 {settings.SELECTOR_TARGET_MIN}-{settings.SELECTOR_TARGET_MAX} 檔範圍")

    average_allocation = sum(item["final_allocation"] for item in held.values()) / count if count else 0.0
    if 0 < average_allocation < settings.MIN_AVERAGE_HOLDING_RATIO:
        score += 0.5
        warnings.append(f"平均持股 {average_allocation:.1%}，過小恐有手續費風險")

    return score, warnings


def score_cash_adequacy(cash_ratio: float) -> tuple[float, list[str]]:
    """維度 4：現金充足度。"""

    if cash_ratio < settings.CASH_INSUFFICIENT_RATIO:
        return 1.0, [f"現金 {cash_ratio:.1%}，應急能力不足"]
    return 0.0, []


def score_market_adaptation(cash_ratio: float, market_condition: dict) -> tuple[float, list[str]]:
    """維度 5：市場環境適應性（大跌/高波動時，現金是否足夠）。"""

    is_large_decline = market_condition.get("is_large_decline", False)
    is_high_volatility = market_condition.get("volatility_level") == "HIGH"
    if (is_large_decline or is_high_volatility) and cash_ratio < settings.CASH_LOW_FOR_VOLATILE_MARKET_RATIO:
        return 1.0, ["大盤大跌或高波動，現金比例不足以應對"]
    return 0.0, []


def classify_risk_level(risk_score: float) -> str:
    if risk_score <= settings.RISK_SCORE_LOW_MAX:
        return "LOW"
    if risk_score <= settings.RISK_SCORE_MEDIUM_MAX:
        return "MEDIUM"
    if risk_score <= settings.RISK_SCORE_HIGH_MAX:
        return "HIGH"
    return "HIGH"


def build_suggested_adjustments(
    allocation_plan: dict,
    industry_totals: dict,
    stock_sectors: dict,
    cash_ratio: float,
    market_condition: dict,
) -> dict:
    """依照 risk_checker.txt【調整建議邏輯】的對照表，產生具體調整建議。

    5 個風險維度裡，維度3（持股結構）、維度5（市場適應性）原本完全沒有
    對應的修正邏輯——維度3 扣分了但 Allocator 不知道要加減幾檔；維度5
    要求大跌/高波動時現金 >= CASH_LOW_FOR_VOLATILE_MARKET_RATIO(20%)，
    但現金調整原本只在 < CASH_INSUFFICIENT_RATIO(10%) 才觸發，兩個門檻
    對不起來，現金在 10%-20% 之間、又剛好大跌時，維度5 扣分但完全修不到。
    這裡把兩個補上。
    """

    adjustments: dict[str, dict] = {}

    for code, item in allocation_plan.items():
        ratio = item["final_allocation"]
        if code == settings.TSMC_STOCK_CODE and ratio > settings.SINGLE_STOCK_HIGH_RATIO:
            adjustments[code] = {
                "current": round(ratio, 4),
                "suggested": settings.TSMC_ALLOCATION_LIMIT - 0.05,
                "reason": "單支過度集中，降低占比",
            }
        elif code != settings.TSMC_STOCK_CODE and ratio > settings.SINGLE_STOCK_HIGH_RATIO:
            adjustments[code] = {
                "current": round(ratio, 4),
                "suggested": settings.SINGLE_STOCK_WARN_RATIO,
                "reason": "單支占比過高，降低到集中度警戒線以下",
            }

    most_concentrated_sector = max(industry_totals, key=industry_totals.get, default=None)
    if most_concentrated_sector and industry_totals[most_concentrated_sector] > settings.INDUSTRY_HIGH_RATIO:
        overweight_codes = sorted(
            (c for c, s in stock_sectors.items() if s == most_concentrated_sector and c in allocation_plan),
            key=lambda c: allocation_plan[c]["final_allocation"],
        )
        if overweight_codes:
            code_to_trim = overweight_codes[0]
            adjustments[code_to_trim] = {
                "current": round(allocation_plan[code_to_trim]["final_allocation"], 4),
                "suggested": 0.0,
                "reason": f"{most_concentrated_sector}股過度集中，移除該檔",
            }

    # 維度3：持股結構——檔數不在範圍內，或平均持股太小（太小的話用減碼檔數解，
    # 檔數變少、每檔平均分到的比例自然變大，跟 Compliance 那邊的
    # stock_count_adjustment 是同一套邏輯，重用 allocator.decide_stock_list_by_rules()）。
    held = {code: item for code, item in allocation_plan.items() if item["target_shares"] > 0}
    held_count = len(held)
    average_allocation = sum(item["final_allocation"] for item in held.values()) / held_count if held_count else 0.0
    holding_too_small = 0 < average_allocation < settings.MIN_AVERAGE_HOLDING_RATIO
    count_too_high = held_count > settings.SELECTOR_TARGET_MAX
    count_too_low = held_count < settings.SELECTOR_TARGET_MIN

    if count_too_high or holding_too_small:
        excess = max(held_count - settings.SELECTOR_TARGET_MAX, 1 if holding_too_small else 0)
        adjustments["stock_count_adjustment"] = {
            "current": held_count,
            "target": f"{settings.SELECTOR_TARGET_MAX} 或更少",
            "action": f"移除 {excess} 檔配置最低的股票，減少檔數以拉高平均持股比例",
        }
    elif count_too_low:
        shortage = settings.SELECTOR_TARGET_MIN - held_count
        adjustments["stock_count_adjustment"] = {
            "current": held_count,
            "target": f"{settings.SELECTOR_TARGET_MIN} 或更多",
            "action": f"加入 {shortage} 檔新股票",
        }

    # 維度4/5：現金不足——平常門檻是安全水位下限(10%)，但大跌/高波動時門檻
    # 拉高到 20%（跟維度5 score_market_adaptation() 用同一個判斷條件）。
    is_large_decline = market_condition.get("is_large_decline", False)
    is_high_volatility = market_condition.get("volatility_level") == "HIGH"
    cash_floor = (
        settings.CASH_LOW_FOR_VOLATILE_MARKET_RATIO
        if (is_large_decline or is_high_volatility)
        else settings.CASH_INSUFFICIENT_RATIO
    )
    if cash_ratio < cash_floor:
        adjustments["cash"] = {
            "current": round(cash_ratio, 4),
            "suggested": round(cash_floor + settings.CASH_SAFETY_BUFFER, 4),
            "reason": "大跌/高波動時現金不足以應對" if cash_floor != settings.CASH_INSUFFICIENT_RATIO else "現金不足安全水位，增加現金比例",
        }

    return adjustments


class RiskCheckerAgent(BaseAgent):
    name = "risk_checker"

    def run(self, state: PipelineState) -> dict:
        allocation_plan = state["allocation_plan"]
        allocation_summary = state["allocation_summary"]
        market_condition = state["market_condition"]
        stock_sectors = {c["code"]: c.get("sector", "未分類") for c in state["candidate_pool"]}
        cash_ratio = allocation_summary.get("cash_ratio", 0.0)

        single_stock_score, single_stock_warnings = score_single_stock_concentration(allocation_plan)
        industry_score, industry_warnings, industry_totals = score_industry_concentration(
            allocation_plan, stock_sectors
        )
        structure_score, structure_warnings = score_position_structure(allocation_plan)
        cash_score, cash_warnings = score_cash_adequacy(cash_ratio)
        market_score, market_warnings = score_market_adaptation(cash_ratio, market_condition)

        risk_score = round(
            single_stock_score + industry_score + structure_score + cash_score + market_score, 2
        )
        risk_warnings = single_stock_warnings + industry_warnings + structure_warnings + cash_warnings + market_warnings

        risk_attempt = state.get("risk_attempt", 0) + 1
        risk_assessment = {
            "overall_risk_level": classify_risk_level(risk_score),
            "risk_score": risk_score,
            "score_breakdown": {
                "single_stock_concentration": single_stock_score,
                "industry_concentration": industry_score,
                "position_structure": structure_score,
                "cash_adequacy": cash_score,
                "market_adaptation": market_score,
            },
            "risk_warnings": risk_warnings,
            "retry_count": risk_attempt,
        }

        is_high_risk = risk_score >= settings.RISK_SCORE_ACCEPT_THRESHOLD
        pending_feedback_source = None
        feedback_history = list(state.get("feedback_history", []))

        if not is_high_risk:
            risk_assessment["decision"] = {
                "status": ACCEPT,
                "reason": f"風險分數 {risk_score} < {settings.RISK_SCORE_ACCEPT_THRESHOLD}，可接受",
            }
            risk_assessment["next_step"] = "PROCEED_TO_COMPLIANCE"
        elif risk_attempt <= settings.MAX_RISK_CHECK_RETRIES:
            risk_assessment["decision"] = {
                "status": REJECT_NEED_ADJUSTMENT,
                "reason": f"風險分數 {risk_score} >= {settings.RISK_SCORE_ACCEPT_THRESHOLD}，必須調整",
            }
            risk_assessment["suggested_adjustments"] = build_suggested_adjustments(
                allocation_plan, industry_totals, stock_sectors, cash_ratio, market_condition
            )
            risk_assessment["next_step"] = "FEEDBACK_TO_ALLOCATOR"
            pending_feedback_source = "risk"
            feedback_history.append(
                {
                    "iteration": risk_attempt,
                    "from": "Risk Checker",
                    "to": "Allocator",
                    "issue": "; ".join(risk_warnings) or f"風險分數 {risk_score}",
                    "adjustment": "見 suggested_adjustments",
                }
            )
        else:
            risk_assessment["decision"] = {
                "status": STILL_HIGH_BUT_ACCEPT,
                "reason": "已達最大重試次數，風險仍偏高，交由 Meta Agent 最終決策",
            }
            risk_assessment["next_step"] = "PROCEED_TO_COMPLIANCE_WITH_WARNING"

        return {
            "risk_assessment": risk_assessment,
            "risk_attempt": risk_attempt,
            "pending_feedback_source": pending_feedback_source,
            "feedback_history": feedback_history,
        }
