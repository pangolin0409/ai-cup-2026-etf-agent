"""
跨天記憶庫（ADR-0012，#26）：原本散在 6 處的跨天記憶集中成一個 memory_store.json。

三層（欄位、寫入者、重置規則見 ADR-0012 的表格）：
- stocks：個股記憶 {代號: {position_tag, breakout_seen, sold_out_on, over_limit_since}}，
  沒有值的欄位不存，整檔沒記憶就不留這個代號。
- portfolio：投組記憶 {active_share_streak, last_target_weights, layer3_codes}。
- market：市場記憶 {semiconductor_risk_off}。

資料流（「先寫提案、settle 落定」）：
1. main.py 開頭 load_memory_store() → memory_to_pipeline_inputs() 轉成各 Agent 原本吃的
   state 欄位（overage_tracker、reentry_cooldown_tracker…），attach_position_memory()
   把倉位標籤補回持股——Agent 與規則函式都不用改。
2. main.py 跑完 build_memory_proposal() 收集提案，存進當天的 plan_record，
   不直接寫記憶庫：同一天重跑 main.py 才不會讀到自己上一次的提案。
3. settle.py 依實際成交 commit_memory() 落定，save_memory_store() 寫入並另存歷史檔。

倉位標籤不放提案：settle_positions() 本來就依成交算好（未成交沿用舊標籤），落定時
直接從結算後持股拆出來（split_position_memory()），持倉檔不再存這兩個欄位。
"""

import copy
import json

from config import settings
from utils.runtime.trading_calendar import is_on_or_after_competition_start

POSITION_MEMORY_KEYS = ("position_tag", "breakout_seen")
INITIAL_ACTIVE_SHARE_STREAK = {"consecutive_fail_days": 0, "last_date": None}
INITIAL_RISK_OFF_STATE = {"active": False, "hold_days_remaining": 0}


def empty_memory() -> dict:
    return {
        "as_of": None,
        "stocks": {},
        "portfolio": {
            "active_share_streak": dict(INITIAL_ACTIVE_SHARE_STREAK),
            "last_target_weights": {},
            "layer3_codes": None,
        },
        "market": {"semiconductor_risk_off": dict(INITIAL_RISK_OFF_STATE)},
    }


def load_memory_store() -> dict:
    """檔案不存在（第一次跑）就回傳空記憶，不當成錯誤。"""

    path = settings.MEMORY_STORE_PATH
    if not path.exists():
        return empty_memory()
    return json.loads(path.read_text(encoding="utf-8"))


def save_memory_store(memory: dict) -> None:
    """寫入記憶庫，同時存一份 memory_history/memory_{as_of}.json 給回放當起點。"""

    content = json.dumps(memory, ensure_ascii=False, indent=2)
    settings.MEMORY_STORE_PATH.parent.mkdir(parents=True, exist_ok=True)
    settings.MEMORY_STORE_PATH.write_text(content, encoding="utf-8")
    settings.MEMORY_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    (settings.MEMORY_HISTORY_DIR / f"memory_{memory['as_of']}.json").write_text(content, encoding="utf-8")


# ---------------------------------------------------------------------------
# 記憶庫 → Agent 原本吃的 state 欄位
# ---------------------------------------------------------------------------


def _stock_field(memory: dict, field: str) -> dict:
    return {code: entry[field] for code, entry in memory["stocks"].items() if entry.get(field) is not None}


def memory_to_pipeline_inputs(memory: dict) -> dict:
    """轉成舊的四份追蹤器格式。開賽前的超限與 Active Share 紀錄丟棄（ADR-0008，正賽重新起算）。"""

    overage_tracker = {
        code: {"over_since": over_since}
        for code, over_since in _stock_field(memory, "over_limit_since").items()
        if is_on_or_after_competition_start(over_since)
    }
    active_share_streak = memory["portfolio"]["active_share_streak"]
    last_date = active_share_streak.get("last_date")
    if not last_date or not is_on_or_after_competition_start(last_date):
        active_share_streak = dict(INITIAL_ACTIVE_SHARE_STREAK)
    return {
        "overage_tracker": overage_tracker,
        "reentry_cooldown_tracker": _stock_field(memory, "sold_out_on"),
        "risk_off_state": dict(memory["market"]["semiconductor_risk_off"]),
        "active_share_streak": dict(active_share_streak),
    }


def attach_position_memory(holdings: dict, memory: dict) -> dict:
    """把記憶庫的倉位標籤補回持股（Strategist、settle_positions() 都從持股讀標籤）。"""

    attached = {}
    for code, holding in holdings.items():
        position_memory = {key: value for key, value in memory["stocks"].get(code, {}).items() if key in POSITION_MEMORY_KEYS}
        attached[code] = {**holding, **position_memory}
    return attached


def split_position_memory(holdings: dict) -> tuple[dict, dict]:
    """結算後持股 → (不含標籤的持股, {代號: 倉位標籤})。"""

    plain_holdings = {
        code: {key: value for key, value in holding.items() if key not in POSITION_MEMORY_KEYS}
        for code, holding in holdings.items()
    }
    position_memory = {
        code: {key: holding[key] for key in POSITION_MEMORY_KEYS if key in holding}
        for code, holding in holdings.items()
    }
    return plain_holdings, position_memory


# ---------------------------------------------------------------------------
# main.py：state → 提案；settle.py：提案＋成交 → 落定
# ---------------------------------------------------------------------------


def build_memory_proposal(
    final_state: dict, risk_off_state: dict, active_share_streak: dict, layer3_codes: list[str]
) -> dict:
    """收集本次 pipeline 的記憶提案（倉位標籤除外，見模組說明）。

    last_target_weights 只存不讀（#27 會用）：Allocator 這一輪的 final_allocation，賣光的不留。
    layer3_codes：今天讀到的 Layer3 原始名單，隔天比對名單有沒有換（#33）。
    """

    return {
        "date": final_state["date"],
        "reentry_cooldown_tracker": final_state.get("reentry_cooldown_tracker", {}),
        "overage_tracker": final_state.get("overage_tracker", {}),
        "active_share_streak": active_share_streak,
        "last_target_weights": {
            code: item["final_allocation"]
            for code, item in final_state.get("allocation_plan", {}).items()
            if item.get("target_shares", 0) > 0
        },
        "semiconductor_risk_off": risk_off_state,
        "layer3_codes": sorted(layer3_codes),
    }


def _settled_sold_out_on(previous: dict, proposed: dict, settled_holdings: dict, plan_date: str) -> dict:
    """今天提案全賣、但結算後還有持股（沒成交）的，沿用前一天的紀錄——全賣有成交才開始冷卻。"""

    previous_sold_out_on = _stock_field(previous, "sold_out_on")
    settled = {}
    for code, sold_out_on in proposed.items():
        not_filled = sold_out_on == plan_date and settled_holdings.get(code, {}).get("shares", 0) > 0
        if not not_filled:
            settled[code] = sold_out_on
        elif code in previous_sold_out_on:
            settled[code] = previous_sold_out_on[code]
    return settled


def _build_stocks_layer(position_memory: dict, sold_out_on: dict, over_limit_since: dict) -> dict:
    stocks: dict = {}
    for code, fields in position_memory.items():
        stocks.setdefault(code, {}).update(fields)
    for code, date in sold_out_on.items():
        stocks.setdefault(code, {})["sold_out_on"] = date
    for code, date in over_limit_since.items():
        stocks.setdefault(code, {})["over_limit_since"] = date
    return {code: stocks[code] for code in sorted(stocks)}


def commit_memory(previous: dict, proposal: dict | None, settled_holdings: dict, settled_date: str) -> dict:
    """落定今天的記憶。

    Args:
        previous: 前一次落定的記憶庫。
        proposal: 當天 plan_record 的記憶提案；None＝那天沒寫 D-Plan，除倉位標籤外沿用前一天。
        settled_holdings: 結算後持股（含 settle_positions() 依成交算好的倉位標籤）。
        settled_date: 結算日（＝提案的 D-Plan 日期）。
    """

    _, position_memory = split_position_memory(settled_holdings)
    if proposal is None:
        committed = copy.deepcopy(previous)
        sold_out_on = _stock_field(previous, "sold_out_on")
        over_limit_since = _stock_field(previous, "over_limit_since")
    else:
        committed = empty_memory()
        committed["portfolio"] = {
            "active_share_streak": proposal["active_share_streak"],
            "last_target_weights": proposal["last_target_weights"],
            "layer3_codes": proposal.get("layer3_codes"),
        }
        committed["market"] = {"semiconductor_risk_off": proposal["semiconductor_risk_off"]}
        sold_out_on = _settled_sold_out_on(previous, proposal["reentry_cooldown_tracker"], settled_holdings, proposal["date"])
        over_limit_since = {code: entry["over_since"] for code, entry in proposal["overage_tracker"].items()}
    committed["stocks"] = _build_stocks_layer(position_memory, sold_out_on, over_limit_since)
    committed["as_of"] = settled_date
    return committed
