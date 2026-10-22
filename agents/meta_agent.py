"""
Meta Agent - 整合決策並生成每日報告書

決策邏輯（決策 1️⃣ Compliance、決策 2️⃣ Risk）完全依照 prompts/meta.txt 原本的
if/elif 表格轉譯成確定性 Python，這個安全開關（尤其是 CRITICAL_FAILURE →
FALLBACK_TO_CASH）不能讓模型有機會判斷錯而不降級，所以是 code 決定，不受 LLM
影響。報告書裡數字/清單類的部分（配置方案、交易清單、調整歷史）也是 code
產生，保證精確。LLM 負責的是四段敘述文字（決策摘要說明、風險解讀、合規解讀、
警告建議），這是報告書裡真正需要「解釋、不只是複述數字」的地方，且有圍籬
檢查關鍵數字/狀態代碼有沒有正確出現在文字裡；LLM 不可用或輸出不合格時，
退回沒有敘述段落、只有條列重點的版本（報告書本身依然完整，8 個部分都在）。
"""

import json

from config import settings
from agents.base_agent import BaseAgent
from utils.llm.gemini_client import GeminiClient
from utils.llm.prompt_loader import load_prompt_text
from utils.runtime.state_manager import PipelineState, now_iso
from utils.llm.validator import validate_meta_narrative_llm_output

ACCEPT = "ACCEPT"
ACCEPT_WITH_RISK_WARNING = "ACCEPT_WITH_RISK_WARNING"
ACCEPT_WITH_COMPLIANCE_WARNING = "ACCEPT_WITH_COMPLIANCE_WARNING"
ACCEPT_WITH_DOUBLE_WARNING = "ACCEPT_WITH_DOUBLE_WARNING"
FALLBACK_TO_CASH = "FALLBACK_TO_CASH"

META_PROMPT_PATH = settings.PROMPTS_DIR / "meta.txt"

EMPTY_NARRATIVE = {
    "decision_summary_narrative": "",
    "risk_narrative": "",
    "compliance_narrative": "",
    "warnings_narrative": "",
}


def decide_final_status(risk_assessment: dict, compliance_check: dict) -> tuple[str, str]:
    """決策 1️⃣ + 2️⃣：回傳 (status, reasoning)。"""

    compliance_status = compliance_check.get("compliance_status")
    risk_level = risk_assessment.get("overall_risk_level", "LOW")

    if compliance_status == "CRITICAL_FAILURE":
        return FALLBACK_TO_CASH, "配置方案有關鍵缺陷（現金為負），無法修復，採用保守方案：100% 現金。"

    is_high_risk = risk_level == "HIGH"
    compliance_failed_but_proceed = compliance_status == "FAIL_BUT_PROCEED"

    if not is_high_risk and not compliance_failed_but_proceed:
        return ACCEPT, "合規檢查通過，風險等級可接受，配置方案通過。"
    if is_high_risk and not compliance_failed_but_proceed:
        return ACCEPT_WITH_RISK_WARNING, "合規但風險偏高，接受配置並加強風險警告。"
    if not is_high_risk and compliance_failed_but_proceed:
        return ACCEPT_WITH_COMPLIANCE_WARNING, "違規項無法消除，已反饋 2 次，接受該配置並密切監控。"
    return ACCEPT_WITH_DOUBLE_WARNING, "既不完全合規也有風險，接受配置但需雙重警告，密切監控。"


def build_allocation_table(allocation_plan: dict, stock_details: dict, candidate_pool: list[dict]) -> list[dict]:
    """配置方案明細，依配置比例由高到低排序，附上 Selector 的選股理由（方案A：報酬優先）。

    產業別從 candidate_pool（系統資料）查，不是從 stock_details 查——LLM 選股時
    輸出的 stock_details 是它自己重新組的 JSON，不一定會照抄系統給的 sector 欄位，
    直接信任它會在 LLM 路徑下讓報告書整排顯示「未分類」。
    """

    sector_by_code = {c["code"]: c.get("sector", "未分類") for c in candidate_pool}
    held = {code: item for code, item in allocation_plan.items() if item["target_shares"] > 0}
    ranked_codes = sorted(held, key=lambda c: held[c]["final_allocation"], reverse=True)
    return [
        {
            "code": code,
            "sector": sector_by_code.get(code, "未分類"),
            "lots": held[code]["target_shares"] // settings.SHARES_PER_LOT,
            "allocation_pct": held[code]["final_allocation"],
            "reason": stock_details.get(code, {}).get("reason", "依配置公式計算"),
        }
        for code in ranked_codes
    ]


def build_trading_execution(allocation_plan: dict) -> dict:
    buy_list = [
        {
            "stock_code": code,
            "target_shares": item["target_shares"],
            "current_shares": item["current_holding"],
            "shares_to_buy": item["shares_to_trade"],
            "estimated_cost": item["trade_cost"],
        }
        for code, item in allocation_plan.items()
        if item["trade_action"] == "BUY"
    ]
    sell_list = [
        {
            "stock_code": code,
            "current_shares": item["current_holding"],
            "target_shares": item["target_shares"],
            "shares_to_sell": abs(item["shares_to_trade"]),
            "estimated_proceeds": item["trade_cost"],
        }
        for code, item in allocation_plan.items()
        if item["trade_action"] == "SELL"
    ]
    return {"buy_list": buy_list, "sell_list": sell_list, "execution_order": "先賣後買，確保現金充足"}


def build_feedback_history_summary(feedback_history: list) -> dict:
    return {"total_iterations": len(feedback_history), "iterations": feedback_history}


def collect_warnings(risk_assessment: dict, compliance_check: dict) -> list[str]:
    warnings = list(risk_assessment.get("risk_warnings", []))
    if compliance_check.get("violations"):
        warnings.extend(compliance_check["violations"])
    if compliance_check.get("warning"):
        warnings.append(compliance_check["warning"])
    return warnings


def build_meta_narrative_prompt(
    final_decision: dict,
    configuration_summary: dict,
    risk_summary: dict,
    compliance_summary: dict,
    warnings: list[str],
    feedback_history_summary: dict,
) -> str:
    base_prompt = load_prompt_text(str(META_PROMPT_PATH))
    context = {
        "final_decision": final_decision,
        "configuration_summary": configuration_summary,
        "risk_summary": risk_summary,
        "compliance_summary": compliance_summary,
        "warnings": warnings,
        "feedback_history": feedback_history_summary,
    }
    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】（決策本身已經確定，不可更改，只需要針對這些事實寫敘述）\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        "請輸出【輸出 JSON】格式範例裡的四個欄位。"
    )


def _build_required_facts(final_decision: dict, risk_summary: dict, compliance_summary: dict) -> dict:
    """圍籬要檢查「一定要正確出現在敘述文字裡」的關鍵事實。"""

    facts = {
        "final_decision.status": final_decision["status"],
        "compliance_summary.status": compliance_summary.get("status", ""),
    }
    risk_score = risk_summary.get("risk_score")
    if risk_score is not None:
        facts["risk_summary.risk_score"] = str(risk_score)
    return facts


def _render_allocation_table(allocation_table: list[dict]) -> list[str]:
    if not allocation_table:
        return ["（無持股）"]
    lines = ["| 代碼 | 產業 | 張數 | 配置比例 | 選股理由 |", "|---|---|---|---|---|"]
    lines += [
        f"| {row['code']} | {row['sector']} | {row['lots']} | {row['allocation_pct']:.1%} | {row['reason']} |"
        for row in allocation_table
    ]
    return lines


def _render_trade_table(trade_list: list[dict], share_field: str, amount_field: str, amount_label: str) -> list[str]:
    if not trade_list:
        return ["（無）"]
    lines = [f"| 代碼 | 股數 | {amount_label} |", "|---|---|---|"]
    lines += [
        f"| {trade['stock_code']} | {trade[share_field]:,} | {trade[amount_field]:,.0f} |" for trade in trade_list
    ]
    return lines


def render_report_markdown(
    date: str,
    final_decision: dict,
    configuration_summary: dict,
    allocation_table: list[dict],
    selection_summary: str,
    trading_execution: dict,
    risk_assessment: dict,
    compliance_check: dict,
    feedback_history_summary: dict,
    warnings: list[str],
    narrative: dict,
) -> str:
    """組出 8 個部分的 Markdown 報告書。

    每節先放條列重點（保證精確、一定看得到關鍵數字），
    如果 narrative 裡對應欄位有內容，再接一段 LLM 寫的完整說明。
    """

    def section_with_narrative(bullet_lines: list[str], narrative_text: str) -> list[str]:
        lines = list(bullet_lines)
        if narrative_text:
            lines += ["", narrative_text]
        return lines

    lines = [
        "# 台股量化投資決策報告書",
        "",
        f"日期：{date}",
        f"生成時間：{now_iso()}",
        "",
        "## 1. 決策摘要",
    ]
    lines += section_with_narrative(
        [
            f"- 最終決策：{final_decision['status']}",
            f"- 配置方案：{configuration_summary['total_stocks']} 檔持股，"
            f"{configuration_summary['investment_ratio']:.0%} 投資率，"
            f"{configuration_summary['cash_ratio']:.0%} 現金",
            f"- 風險等級：{configuration_summary['risk_level']} "
            f"({risk_assessment.get('risk_score', 0)}/10)",
            f"- 合規狀態：{configuration_summary['compliance_status']}",
        ],
        narrative.get("decision_summary_narrative", ""),
    )
    lines += ["", "## 2. 配置方案與選股策略"]
    if selection_summary:
        lines += [selection_summary, ""]
    lines += _render_allocation_table(allocation_table)
    lines += [
        "",
        "## 3. 交易執行清單",
        f"- 執行順序：{trading_execution['execution_order']}",
        "",
        f"### 買入（{len(trading_execution['buy_list'])} 檔）",
    ]
    lines += _render_trade_table(trading_execution["buy_list"], "shares_to_buy", "estimated_cost", "預估成本")
    lines += ["", f"### 賣出（{len(trading_execution['sell_list'])} 檔）"]
    lines += _render_trade_table(trading_execution["sell_list"], "shares_to_sell", "estimated_proceeds", "預估收入")
    lines += ["", "## 4. 風險評估"]
    lines += section_with_narrative(
        [
            f"- 風險等級：{risk_assessment.get('overall_risk_level', 'N/A')}",
            f"- 風險評分：{risk_assessment.get('risk_score', 'N/A')}/10",
            "- 主要風險點：" + ("；".join(risk_assessment.get("risk_warnings", [])) or "無"),
        ],
        narrative.get("risk_narrative", ""),
    )
    lines += ["", "## 5. 合規檢查"]
    lines += section_with_narrative(
        [
            f"- 狀態：{compliance_check.get('compliance_status', 'N/A')}",
            "- 違規項：" + ("；".join(compliance_check.get("violations", [])) or "無"),
        ],
        narrative.get("compliance_narrative", ""),
    )
    lines += [
        "",
        "## 6. 調整歷史",
        f"- 反饋次數：{feedback_history_summary['total_iterations']}",
        "",
        "## 7. 警告和注意事項",
    ]
    warning_bullets = [f"- {w}" for w in warnings] if warnings else ["- 無"]
    lines += section_with_narrative(warning_bullets, narrative.get("warnings_narrative", ""))
    lines += [
        "",
        "## 8. 簽署",
        f"由 AI Agent System 自動生成（{now_iso()}）",
    ]
    return "\n".join(lines)


class MetaAgent(BaseAgent):
    name = "meta_agent"

    def __init__(self, gemini_client: GeminiClient | None = None) -> None:
        self.gemini_client = gemini_client or GeminiClient(model=settings.GEMINI_LITE_MODEL)  # 只把算好的事實寫成段落

    def run(self, state: PipelineState) -> dict:
        risk_assessment = state["risk_assessment"]
        compliance_check = state["compliance_check"]
        allocation_plan = state["allocation_plan"]
        allocation_summary = state["allocation_summary"]

        status, reasoning = decide_final_status(risk_assessment, compliance_check)

        if status == FALLBACK_TO_CASH:
            final_decision = {"status": status, "timestamp": now_iso(), "reasoning": reasoning}
            configuration_summary = {
                "total_stocks": 0,
                "investment_ratio": 0.0,
                "cash_ratio": 1.0,
                "risk_level": "MINIMUM",
                "compliance_status": "SAFE",
            }
            # 沒有 execution_order/sell_list 是清單而非字串的話，render_report_markdown
            # 會直接 KeyError 或把字串當清單疊代，所以這裡跟正常分支用同一種格式。
            current_holdings = state["current_holdings"]
            market_data = state.get("market_data", {})
            sell_list = [
                {
                    "stock_code": code,
                    "current_shares": holding["shares"],
                    "target_shares": 0,
                    "shares_to_sell": holding["shares"],
                    "estimated_proceeds": holding["shares"] * market_data.get(code, {}).get("close", 0.0),
                }
                for code, holding in current_holdings.items()
                if holding.get("shares", 0) > 0
            ]
            trading_execution = {"buy_list": [], "sell_list": sell_list, "execution_order": "全部平倉，改持 100% 現金"}
            allocation_table = []
            selection_summary = "配置有關鍵缺陷無法修復，已降級為 100% 現金，本日不選股。"
            warnings = ["配置無法修復，已降級為 100% 現金"]
        else:
            final_decision = {"status": status, "timestamp": now_iso(), "reasoning": reasoning}
            configuration_summary = {
                "total_stocks": allocation_summary.get("total_stocks", 0),
                "investment_ratio": allocation_summary.get("total_final_allocation", 0.0),
                "cash_ratio": allocation_summary.get("cash_ratio", 0.0),
                "risk_level": risk_assessment.get("overall_risk_level", "LOW"),
                "compliance_status": compliance_check.get("compliance_status", "PASS"),
            }
            trading_execution = build_trading_execution(allocation_plan)
            allocation_table = build_allocation_table(
                allocation_plan, state.get("stock_details", {}), state.get("candidate_pool", [])
            )
            selection_summary = state.get("selection_summary", "")
            warnings = collect_warnings(risk_assessment, compliance_check)

        feedback_history_summary = build_feedback_history_summary(state.get("feedback_history", []))

        risk_summary = {
            "overall_risk_level": risk_assessment.get("overall_risk_level"),
            "risk_score": risk_assessment.get("risk_score"),
            "key_risks": risk_assessment.get("risk_warnings", []),
        }
        compliance_summary = {
            "status": compliance_check.get("compliance_status"),
            "violations": compliance_check.get("violations", []),
        }

        prompt = build_meta_narrative_prompt(
            final_decision, configuration_summary, risk_summary, compliance_summary, warnings, feedback_history_summary
        )
        required_facts = _build_required_facts(final_decision, risk_summary, compliance_summary)
        schema_validator = lambda result: validate_meta_narrative_llm_output(result, required_facts)  # noqa: E731
        fallback_fn = lambda: dict(EMPTY_NARRATIVE)  # noqa: E731

        narrative, source = self.gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)
        decision_sources = dict(state.get("decision_sources", {}))
        decision_sources["meta_report"] = source

        report_markdown = render_report_markdown(
            state["date"],
            final_decision,
            configuration_summary,
            allocation_table,
            selection_summary,
            trading_execution,
            risk_assessment,
            compliance_check,
            feedback_history_summary,
            warnings,
            narrative,
        )

        final_decision_full = {
            "final_decision": final_decision,
            "configuration_summary": configuration_summary,
            "trading_execution": trading_execution,
            "risk_summary": risk_summary,
            "compliance_summary": compliance_summary,
            "feedback_history": feedback_history_summary,
            "warnings": warnings,
            "report_generation": {
                "report_type": "DAILY_INVESTMENT_DECISION",
                "generated_at": now_iso(),
                "status": "READY_FOR_SUBMISSION",
            },
        }

        return {
            "final_decision": final_decision_full,
            "final_report": report_markdown,
            "decision_sources": decision_sources,
        }
