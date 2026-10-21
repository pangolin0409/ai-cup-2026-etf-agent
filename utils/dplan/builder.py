"""
D-Plan 組裝：從 pipeline 的 final_state 依序組出各段，加上 agent_metadata，寫檔。

不做什麼：不驗證（validation.py）；呼叫端要先驗證再呼叫 write_dplan()。
上游：main.py。下游：reports/{作業日}/D-Plan_<team_id>_<trade_date>.json、logs/inference_narration_<date>.json。
"""

import hashlib
import json
from pathlib import Path
from typing import Callable

from config import settings
from utils.dplan.common import DPlanInputs, DPlanValidationError, now_taipei_iso
from utils.dplan.evidence import _append_layer3_sources, build_observations, build_sources
from utils.dplan.orders import build_decisions_and_no_trade, build_orders
from utils.dplan.reasoning import build_inferences, build_market_view
from utils.llm.gemini_client import GeminiClient
from utils.dplan.inference_narrator import narrate_inferences
from utils.runtime.report_paths import reports_dir_for_plan
from utils.dplan.market_view_narrator import narrate_market_view
from utils.data.selection_outputs import load_layer2_scores, load_plain_summaries


_CODE_VERSION_GLOB_DIRS = ["agents", "agents/allocator", "prompts"]
_CODE_VERSION_EXTRA_FILES = ["config/settings.py"]


def compute_code_version() -> str:
    """用會影響決策行為的檔案內容算 sha256 前 12 碼，當成 code_version。

    內容雜湊比手動維護版本號可靠：只要 agents/*.py、agents/allocator/*.py、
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


def build_default_narrators() -> tuple[Callable | None, Callable | None]:
    """(個股推論 narrator, 大盤研判 narrator)；關閉或沒有 LLM 設定時都回 None（全用程式模板）。"""

    if not settings.ENABLE_LLM_INFERENCE:
        return None, None
    writer_client = GeminiClient()
    judge_client = GeminiClient(model=settings.GEMINI_JUDGE_MODEL)
    if not writer_client.is_available():
        return None, None
    return (
        lambda blackboards: narrate_inferences(blackboards, writer_client, judge_client),
        lambda blackboard: narrate_market_view(blackboard, writer_client, judge_client),
    )


def save_narration_log(date: str, narration_log: dict[str, dict]) -> Path | None:
    """每檔推論用了 LLM 版還是模板版、重寫幾次、每次失敗原因，事後檢查用。

    通過幾段的統計由 main.py 寫進事件檔（utils/runtime/run_events.py collect_dplan_events）。"""

    if not narration_log:
        return None
    settings.LOGS_DIR.mkdir(parents=True, exist_ok=True)
    path = settings.LOGS_DIR / f"inference_narration_{date}.json"
    path.write_text(json.dumps(narration_log, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def _resolve_narrators(narrator: Callable | None, market_narrator: Callable | None) -> tuple[Callable | None, Callable | None]:
    """呼叫端沒傳的 narrator 用 build_default_narrators() 補上。"""

    if narrator is not None and market_narrator is not None:
        return narrator, market_narrator
    default_narrator, default_market_narrator = build_default_narrators()
    return narrator or default_narrator, market_narrator or default_market_narrator


def load_dplan_inputs(final_state: dict) -> DPlanInputs:
    """final_state 的欄位＋Layer2 分數、Layer3 白話總結（讀檔）。"""

    allocation_plan = final_state["allocation_plan"]
    relevant_codes = _relevant_codes(allocation_plan)
    all_layer3_summaries = load_plain_summaries()
    return DPlanInputs(
        date=final_state["date"],
        relevant_codes=relevant_codes,
        market_data=final_state["market_data"],
        market_condition=final_state["market_condition"],
        stock_details=final_state["stock_details"],
        signal_analysis=final_state["signal_analysis"],
        allocation_plan=allocation_plan,
        allocation_summary=final_state["allocation_summary"],
        account_value=final_state["account_value"],
        semiconductor_risk_off=final_state.get("semiconductor_risk_off", {}),
        active_etf_holdings=final_state.get("active_etf_holdings", {}),
        layer2_scores=load_layer2_scores(),
        layer3_entries={code: all_layer3_summaries[code] for code in relevant_codes if code in all_layer3_summaries},
        semiconductor_codes={
            c["code"] for c in final_state.get("candidate_pool", []) if c.get("sector") == settings.SEMICONDUCTOR_SECTOR_NAME
        },
    )


def _sox_as_of_date(semiconductor_risk_off: dict) -> str | None:
    """有 ^SOX 累積報酬才列 S6 來源。"""

    if semiconductor_risk_off.get("sox_cumulative_return_pct") is None:
        return None
    return semiconductor_risk_off.get("sox_as_of_date")


def build_dplan(
    final_state: dict,
    team_id: str,
    run_started_at: str,
    narrator: Callable[[dict[str, dict]], dict[str, dict]] | None = None,
    market_narrator: Callable[[dict], dict] | None = None,
    narration_log: dict[str, dict] | None = None,
) -> dict:
    """narrator（個股推論）、market_narrator（大盤研判）不傳就用 build_default_narrators()
    （依設定決定要不要用 LLM 寫）。

    narration_log：呼叫端傳一個空 dict 進來，會被填入每段文字用了 LLM 還是模板，
    main.py 拿來寫事件檔（#21）；不傳就只寫 logs/inference_narration_{date}.json。"""

    narrator, market_narrator = _resolve_narrators(narrator, market_narrator)
    narration_log = {} if narration_log is None else narration_log
    inputs = load_dplan_inputs(final_state)

    sources = build_sources(inputs.date, _price_basis_date(inputs.market_data, inputs.date),
                            _sox_as_of_date(inputs.semiconductor_risk_off))
    layer3_source_ids = _append_layer3_sources(sources, inputs.layer3_entries)
    index = build_observations(inputs, layer3_source_ids)
    market_view = build_market_view(
        inputs.market_condition, index.market_obs_id, inputs.allocation_summary, inputs.account_value,
        index.sox_obs_id, inputs.semiconductor_risk_off, narrator=market_narrator, narration_log=narration_log,
    )
    inferences, inf_id_by_code = build_inferences(inputs, index, narrator=narrator, narration_log=narration_log)
    save_narration_log(inputs.date, narration_log)
    decisions, no_trade_decisions, decision_id_by_code = build_decisions_and_no_trade(
        inputs.relevant_codes, inputs.allocation_plan, inf_id_by_code, inputs.market_data, inputs.account_value
    )
    orders = build_orders(
        inputs.relevant_codes, inputs.allocation_plan, inputs.market_data, inputs.account_value, decision_id_by_code,
        {decision["decision_id"]: decision["target_weight"] for decision in decisions},
    )
    return {
        "schema_version": settings.DPLAN_SCHEMA_VERSION,
        "doc_type": "D-Plan",
        "team_id": team_id,
        "trade_date": inputs.date,
        "sources": sources,
        "observations": index.observations,
        "market_view": market_view,
        "inferences": inferences,
        "decisions": decisions,
        "no_trade_decisions": no_trade_decisions,
        "orders": orders,
        "agent_metadata": build_agent_metadata(run_started_at, now_taipei_iso()),
    }


def write_dplan(dplan: dict) -> Path:
    """寫到 reports/{作業日}/D-Plan_<team_id>_<trade_date>.json（檔名照指南規約，資料夾見 report_paths.py）。"""

    if not dplan["team_id"]:
        raise DPlanValidationError("team_id 是空的，請在 .env 設定 TEAM_ID 後再產生 D-Plan")

    reports_dir = reports_dir_for_plan(settings.REPORTS_DIR, dplan["trade_date"])
    reports_dir.mkdir(parents=True, exist_ok=True)
    path = reports_dir / f"D-Plan_{dplan['team_id']}_{dplan['trade_date']}.json"
    path.write_text(json.dumps(dplan, ensure_ascii=False, indent=2), encoding="utf-8")
    return path
