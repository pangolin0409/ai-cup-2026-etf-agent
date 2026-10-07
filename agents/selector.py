"""
Selector Agent - 每日從 stock_selection 的 Layer3 輸出，套用「今天」才看得出來
的安全閥，決定實際要送進 Allocator 的股票清單。

【2026-09-24 改版】選股的「判斷」本體（誰是好股票）已經搬到獨立的
stock_selection/ 子系統（Layer1 基本面硬濾網 → Layer2 動能/法人籌碼/營收
加速度多因子打分 → Layer3 總經旗標/法說會 AI 判斷 + 跨股排序），大約每週
跑一次，不是每天。這裡的 Selector 不再重新選股，只做兩件事：

1. 讀 stock_selection 上一次跑出來的 output/layer3_final_selection.json
   當本週基準名單（已經做過 20-30檔動態裁切、持倉保留，見
   stock_selection/layer3_cutoff.py）。
2. 每天用「今天」的市場數據，對這份名單套用當日安全閥
   （is_excluded_by_avoidance_rules：超買、近3日連續重挫）——這是 Layer3
   一週才跑一次沒辦法涵蓋的，股價每天都在動。被踢掉導致檔數跌破官方下限
   （settings.SELECTOR_TARGET_MIN）時，從 Layer3 Stage2 的完整排序
   （output/layer3_stage2_result.json）遞補下一名候選（同樣要先通過當日
   安全閥）。

【2026-09-25 拔掉 Active Share 預防性排除】這份基準名單不再排除跟主動型ETF
重疊過高的股票（2330、2454這種極端共識股）——那個判斷權責放錯地方，這裡
（選股階段）還沒配權重，只能用粗略的二元指標整檔犧牲掉候選股，不管基本面
訊號多強。Active Share 現在完全交給 Allocator 配完權重之後，由 Compliance
Checker 精確驗證＋精確反饋處理（見 agents/compliance_checker.py 的
check_active_share()、agents/allocator.py 的 apply_active_share_feedback()，
已用真實資料驗證：1輪調整就把Active Share從29.1%拉到49.7%），比這裡的粗略
預防更準，不需要在候選階段先犧牲掉候選股。

已知限制：如果 Compliance Checker 判定 CRITICAL_FAILURE 觸發重新選股
（orchestrator.py 的 RESELECT_STOCKS 分支），這個新版 Selector 重跑一次
只會拿到跟上次一模一樣的結果（同一份 layer3_final_selection.json、同一天
的市場數據），不像舊版規則 fallback 那樣至少排序邏輯還有機會選出不同組合。
這是接受的已知限制，不是本次要補的東西。

舊版（MA20/MA60/KD技術面評分 + 6年歷史報酬率排序 + LLM選股）已封存在
agents/_archive/selector_old_ma_kd_strategy.py，不再使用；這裡留下的幾個
函數（calculate_selection_score、calculate_crowdedness、
is_excluded_by_avoidance_rules、calculate_credibility_weighted_return）是
仍在使用中的通用工具函數，分別被 agents/allocator.py
（calculate_selection_score）、utils/dplan_writer.py（calculate_crowdedness
——只當D-Plan觀察事實的旁證，不是硬性排除、calculate_credibility_weighted_
return）依賴，不能刪或搬走。
"""

import csv
import json

from config import settings
from agents.base_agent import BaseAgent
from utils.state_manager import PipelineState

# ---------------------------------------------------------------------------
# 通用工具函數（現役，被本檔案以外的其他模組依賴，見上方模組說明）
# ---------------------------------------------------------------------------


def calculate_selection_score(ma20: float, ma60: float, k: float, d: float) -> float:
    """得分 = (MA20/MA60 - 1.0) x 100 + (K - D) x 5。

    被 agents/allocator.py 的 _describe_addable_candidates() 用來在「股票數
    不足，需要臨時加碼候選股」時，挑技術面較強的股票，跟 Selector 選股策略
    本身無關，是通用的技術面評分公式。
    """

    ma_momentum_score = (ma20 / ma60 - 1.0) * 100
    kd_momentum_score = (k - d) * 5
    return round(ma_momentum_score + kd_momentum_score, 2)


def calculate_crowdedness(code: str, active_etf_holdings: dict) -> dict:
    """這檔股票在幾檔主動型 ETF 前N大出現過、平均權重多少（Active Share 的
    預防性提示，不是精確驗證）。

    跟 Compliance Checker 的 check_active_share() 用同一份
    data/active_etf_holdings.json，但目的不同：這裡只是選股/裁切
    當下的粗略提示（還沒有配置權重，算不出真正的 Active Share），真正精確
    的數字要等 Allocator 配完權重後才能驗證。
    """

    etf_count = 0
    weight_sum = 0.0
    for etf_top_n in active_etf_holdings.values():
        weight = etf_top_n.get(code)
        if weight is not None:
            etf_count += 1
            weight_sum += weight

    total_etfs = len(active_etf_holdings)
    etf_ratio = etf_count / total_etfs if total_etfs else 0.0
    return {
        "etf_count": etf_count,
        "etf_ratio": round(etf_ratio, 2),
        "average_weight": round(weight_sum / etf_count, 4) if etf_count else 0.0,
        "is_crowded": etf_ratio >= settings.ACTIVE_ETF_CROWDEDNESS_HIGH_RATIO,
    }


def is_excluded_by_avoidance_rules(indicators: dict) -> tuple[bool, str]:
    """【規避條件】：超買、近期連續下跌。這是「今天」才看得出來的當日安全閥，
    Layer1-3（一週跑一次）沒辦法涵蓋，新版 Selector 每天都要對候選名單重跑
    這個檢查。

    「極端低價或高價」需要跨股票的分布統計，MVP 先不實作，在 risk_notes 註明。
    """

    if indicators["K"] > indicators["K_90_percentile"]:
        return True, "K 值超買（K > 90分位線）"
    if indicators.get("recent_3day_change_pct", 0.0) <= -0.05:
        return True, "近 3 日累計下跌超過 5%，勢頭已破"
    return False, ""


def calculate_credibility_weighted_return(code: str, historical_return: dict) -> float:
    """可信度加權報酬率 = 歷史報酬率 x min(交易次數 / 滿分交易次數, 1.0)。

    歷史報酬率是 6 年回測的平均結果，交易次數太少（例如 6 年只交易 6 次）代表
    這個數字的統計可信度很低，可能只是運氣好賭中幾次，用交易次數打折，避免
    小樣本僥倖值被誤判成優質股（見 settings.RETURN_CREDIBILITY_TRADES_FULL）。

    目前只剩 utils/dplan_writer.py 在用這個數字組 D-Plan 的 observations
    （不是選股依據，是把它當成 D-Plan 事實佐證的其中一項）。
    """

    record = historical_return.get(code, {})
    raw_return = record.get("return_pct", 0.0)
    trade_count = record.get("trades", 0)
    credibility = min(trade_count / settings.RETURN_CREDIBILITY_TRADES_FULL, 1.0)
    return round(raw_return * credibility, 2)


# ---------------------------------------------------------------------------
# 新版每日流程：讀 Layer3 輸出 + 當日安全閥 + 候補遞補
# ---------------------------------------------------------------------------


def load_layer3_final_selection() -> dict:
    """讀 stock_selection 上一次跑出來的最終候選名單（已經裁切+Active Share
    排除+持倉保留，見 stock_selection/run_layer3.py）。

    找不到檔案就直接大聲失敗，不能悄悄退回空名單——這代表 stock_selection
    根本還沒跑過，是需要人工處理的設定問題，不是可以默默略過的資料缺口。
    """

    if not settings.LAYER3_FINAL_SELECTION_PATH.exists():
        raise FileNotFoundError(
            f"找不到 {settings.LAYER3_FINAL_SELECTION_PATH}，"
            "請先依序跑過 stock_selection/run_layer1.py → run_layer2.py → run_layer3.py"
        )
    with open(settings.LAYER3_FINAL_SELECTION_PATH, encoding="utf-8") as f:
        return json.load(f)


def load_layer3_stage2_ranking() -> list[str]:
    """讀 Layer3 Stage2 的完整排序（含沒被最終選進去的候補股），當候補池用。"""

    with open(settings.LAYER3_STAGE2_RESULT_PATH, encoding="utf-8") as f:
        stage2_result = json.load(f)
    ranked_entries = sorted(stage2_result["final_ranking"], key=lambda entry: entry["adjusted_priority"])
    return [entry["code"] for entry in ranked_entries]


def build_layer2_only_selection() -> dict:
    """軌道二B組專用（2026-09-29新增）：跳過Layer3的AI總經/法說會判斷，直接
    用Layer2量化排序前 SELECTOR_TARGET_MAX 檔當基準名單，用來隔離出Layer3
    對前瞻表現的邊際貢獻——跟 load_layer3_final_selection() 回傳同樣的
    {"selected_codes": [...]} 形狀，讓 SelectorAgent 剩下的邏輯（當日安全閥、
    跌破下限遞補）完全不用改，只換候選名單的來源。
    """

    with open(settings.LAYER2_CANDIDATES_PATH, encoding="utf-8-sig") as f:
        ranked_codes = [row["code"] for row in csv.DictReader(f)]
    return {"selected_codes": ranked_codes[: settings.SELECTOR_TARGET_MAX]}


def build_layer2_only_backfill_ranking() -> list[str]:
    """軌道二B組專用：當日安全閥踢掉太多檔時的候補來源，用Layer2完整排序
    （layer2_candidates.csv 前40檔，比SELECTOR_TARGET_MAX大，有緩衝空間），
    不是Layer3 Stage2排序——B組全程不能碰到任何Layer3的判斷。
    """

    with open(settings.LAYER2_CANDIDATES_PATH, encoding="utf-8-sig") as f:
        return [row["code"] for row in csv.DictReader(f)]


def load_layer3_stage1_rationale() -> dict:
    """讀 Layer3 Stage1 逐股的判斷理由，組 stock_details 的 reason 用。

    找不到檔案不算錯誤（理論上跟 layer3_final_selection.json 一起產生，但
    容許缺檔案時退回空 dict，reason 用通用說明頂替，不中斷整條 pipeline）。
    """

    if not settings.LAYER3_STAGE1_RESULT_PATH.exists():
        return {}
    with open(settings.LAYER3_STAGE1_RESULT_PATH, encoding="utf-8") as f:
        stage1_results = json.load(f)
    return {result["code"]: result for result in stage1_results}


def apply_daily_avoidance_check(codes: list[str], market_data: dict) -> dict:
    """對名單裡每一檔套用當日安全閥（今天的超買/近3日重挫）。

    Returns:
        {"passed": [...], "excluded": {code: reason}}
        passed 維持原本的排序。
    """

    passed: list[str] = []
    excluded: dict[str, str] = {}
    for code in codes:
        indicators = market_data.get(code)
        if not indicators:
            excluded[code] = "查無今日市場數據"
            continue
        is_excluded, reason = is_excluded_by_avoidance_rules(indicators)
        if is_excluded:
            excluded[code] = reason
        else:
            passed.append(code)
    return {"passed": passed, "excluded": excluded}


def backfill_from_stage2_ranking(
    passed_codes: list[str],
    stage2_ranked_codes: list[str],
    unavailable_codes: set[str],
    market_data: dict,
    target_min: int,
) -> dict:
    """今日安全閥踢掉太多檔、跌破官方下限時，從 Layer3 Stage2 的完整排序
    遞補下一名候選。

    候補股一樣要先通過當日安全閥，且不能是今天已經被踢掉的那些
    （unavailable_codes）。

    Args:
        passed_codes: apply_daily_avoidance_check() 過關的原始名單。
        stage2_ranked_codes: Layer3 Stage2 的完整排序（由看好到不看好）。
        unavailable_codes: 不能拿來候補的代碼集合（今天已經被當日安全閥
            排除的那些）。

    Returns:
        {"selected": [...], "backfilled": [...]}
    """

    selected = list(passed_codes)
    backfilled: list[str] = []
    for code in stage2_ranked_codes:
        if len(selected) >= target_min:
            break
        if code in selected or code in unavailable_codes:
            continue
        indicators = market_data.get(code)
        if not indicators:
            continue
        is_excluded, _ = is_excluded_by_avoidance_rules(indicators)
        if is_excluded:
            continue
        selected.append(code)
        backfilled.append(code)
    return {"selected": selected, "backfilled": backfilled}


def _build_stock_reason(
    code: str, stage1_rationale: dict, backfilled_codes: set[str], telecom_swapped_in_codes: set[str]
) -> str:
    if code in telecom_swapped_in_codes:
        return (
            "【半導體risk-off防禦換股】美股費半近期累積跌幅觸發風控訊號，"
            "換入電信防禦股，見 utils/macro_risk_signals.py 的訊號說明"
        )
    stage1_result = stage1_rationale.get(code)
    base_reason = (
        stage1_result["rationale"]
        if stage1_result and stage1_result.get("rationale")
        else "Layer3候選股（查無詳細Stage1判斷紀錄，可能是候補股或資料較舊）"
    )
    if code in backfilled_codes:
        return f"【本日候補遞補】{base_reason}"
    return base_reason


def apply_semiconductor_risk_off_swap(
    selected: list[str], candidate_pool: list[dict], stage2_ranked_codes: list[str]
) -> dict:
    """半導體risk-off防禦模式觸發時，把目前選股清單裡排名最弱的半導體持股，
    換成電信三雄（settings.TELECOM_DEFENSIVE_WHITELIST）裡還沒選進來的——
    一換一進，總檔數不變。見 utils/macro_risk_signals.py 的模組說明：電信
    三雄是150檔候選池裡驗證過，真正跟半導體風險脫鉤的防禦股，不能用
    sector_main/sector_sub整個分類篩，只能用個股白名單。

    「排名最弱」用 stage2_ranked_codes（Layer3 Stage2 的完整跨股排序，由
    看好到不看好）反過來找——越晚出現在排序裡的半導體持股，越優先被換出。

    如果目前選股清單裡的半導體持股數量，比缺少的電信三雄檔數還少，換到
    沒半導體可換就停手，電信股不會硬塞進去撐爆檔數上限。
    """

    sector_by_code = {c["code"]: c.get("sector", "未分類") for c in candidate_pool}
    missing_telecom = [c for c in settings.TELECOM_DEFENSIVE_WHITELIST if c not in selected]
    if not missing_telecom:
        return {"selected": list(selected), "swapped_out": [], "swapped_in": []}

    selected_set = set(selected)
    weakest_semiconductor_first = [
        code
        for code in reversed(stage2_ranked_codes)
        if code in selected_set and sector_by_code.get(code) == settings.SEMICONDUCTOR_SECTOR_NAME
    ]

    updated = list(selected)
    swapped_out: list[str] = []
    swapped_in: list[str] = []
    for telecom_code in missing_telecom:
        if not weakest_semiconductor_first:
            break
        weakest_semiconductor = weakest_semiconductor_first.pop(0)
        updated.remove(weakest_semiconductor)
        updated.append(telecom_code)
        swapped_out.append(weakest_semiconductor)
        swapped_in.append(telecom_code)

    return {"selected": updated, "swapped_out": swapped_out, "swapped_in": swapped_in}


def _build_selection_summary(selected: list, daily_excluded: dict, backfill_result: dict) -> str:
    summary = f"選出 {len(selected)} 檔（延續本週 Layer3 候選名單，套用當日安全閥）"
    if daily_excluded:
        summary += f"；今日安全閥排除 {len(daily_excluded)} 檔：{list(daily_excluded.keys())}"
    if backfill_result["backfilled"]:
        summary += f"；遞補 {len(backfill_result['backfilled'])} 檔：{backfill_result['backfilled']}"
    return summary


def _build_risk_notes(daily_excluded: dict, target_min: int, final_count: int) -> str:
    if final_count < target_min:
        return (
            f"⚠️ 候補後仍只有 {final_count} 檔，低於官方下限 {target_min} 檔——"
            "Layer3候選池與今日安全閥同時大量排除候選股，需要人工確認候選池是否足夠。"
        )
    if not daily_excluded:
        return "今日安全閥沒有排除任何股票，維持本週 Layer3 候選名單。"
    return f"今日安全閥排除 {len(daily_excluded)} 檔，原因：{daily_excluded}"


class SelectorAgent(BaseAgent):
    name = "selector"

    def __init__(
        self,
        selection_loader=load_layer3_final_selection,
        backfill_ranking_loader=load_layer3_stage2_ranking,
    ) -> None:
        """selection_loader / backfill_ranking_loader 預設走正式的Layer3流程；
        軌道二B組（隔離Layer3邊際價值用）注入 build_layer2_only_selection /
        build_layer2_only_backfill_ranking，讓B組全程不接觸Layer3的判斷，
        其餘當日安全閥/遞補邏輯完全共用，不用複製一份。
        """

        self._selection_loader = selection_loader
        self._backfill_ranking_loader = backfill_ranking_loader

    def run(self, state: PipelineState) -> dict:
        market_data = state["market_data"]

        final_selection = self._selection_loader()
        stage1_rationale = load_layer3_stage1_rationale()

        avoidance_result = apply_daily_avoidance_check(final_selection["selected_codes"], market_data)
        daily_excluded = avoidance_result["excluded"]

        backfill_result = {"selected": avoidance_result["passed"], "backfilled": []}
        needs_stage2_ranking = len(avoidance_result["passed"]) < settings.SELECTOR_TARGET_MIN
        risk_off_active = state.get("semiconductor_risk_off", {}).get("active", False)
        stage2_ranked_codes = self._backfill_ranking_loader() if (needs_stage2_ranking or risk_off_active) else []

        if needs_stage2_ranking:
            backfill_result = backfill_from_stage2_ranking(
                avoidance_result["passed"],
                stage2_ranked_codes,
                set(daily_excluded),
                market_data,
                settings.SELECTOR_TARGET_MIN,
            )

        selected = backfill_result["selected"]
        telecom_swap_result = {"selected": selected, "swapped_out": [], "swapped_in": []}
        if risk_off_active:
            telecom_swap_result = apply_semiconductor_risk_off_swap(
                selected, state["candidate_pool"], stage2_ranked_codes
            )
            selected = telecom_swap_result["selected"]

        backfilled_set = set(backfill_result["backfilled"])
        telecom_swapped_in_set = set(telecom_swap_result["swapped_in"])
        stock_details = {
            code: {"reason": _build_stock_reason(code, stage1_rationale, backfilled_set, telecom_swapped_in_set)}
            for code in selected
        }

        decision_sources = dict(state.get("decision_sources", {}))
        decision_sources["selector"] = (
            "deterministic_layer3" if self._selection_loader is load_layer3_final_selection
            else "deterministic_layer2_only"
        )

        selection_summary = _build_selection_summary(selected, daily_excluded, backfill_result)
        if telecom_swap_result["swapped_in"]:
            selection_summary += (
                f"；半導體risk-off防禦換股：換出{telecom_swap_result['swapped_out']}，"
                f"換入{telecom_swap_result['swapped_in']}"
            )

        return {
            "selected_stocks": selected,
            "stock_details": stock_details,
            "selection_summary": selection_summary,
            "risk_notes": _build_risk_notes(daily_excluded, settings.SELECTOR_TARGET_MIN, len(selected)),
            "selector_attempt": state.get("selector_attempt", 0),
            "decision_sources": decision_sources,
        }
