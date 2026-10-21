"""
D-Plan 的執行層：decisions／no_trade_decisions 與 orders。

宣告權重從 Allocator 的目標股數反推，代入官方公式剛好還原同樣股數（指南 §⑥）。
funding_for（資金調度型賣出）刻意不標：單一現金池下難以精確判斷，指南的安全預設是留白。
上游：builder.build_dplan()。
不變量：每檔目前持股恰好落在 decisions 或 no_trade_decisions 其中一邊。
"""

import math

from config import settings
from utils.dplan.common import ADD, BUY, ORDER_BUY, ORDER_SELL, SELL_ALL, SHORT_TEXT_MAX_LENGTH, TRIM, _truncate
from utils.rules.single_stock_overage import limit_for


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
    limit = limit_for(code)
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


def no_trade_reason(item: dict) -> str:
    """不動的理由，推論標題句與 no_trade_decisions 共用。

    不用 item["reasoning"]：沒有 policy_note 時那是 Selector 的選股理由原文，
    寫給內部看、滿是內部用語，不能進 D-Plan。"""

    return item.get("policy_note") or "目標股數與目前持股相同"


def _no_trade_entry(code: str, item: dict, inf_id: str) -> dict:
    return {
        "ticker": code,
        "reason_refs": [inf_id],
        "reason": _truncate(no_trade_reason(item), SHORT_TEXT_MAX_LENGTH),
    }


def _decision_entry(decision_id: str, code: str, action: str, inf_id: str, target_weight: float) -> dict:
    return {
        "decision_id": decision_id,
        "ticker": code,
        "action": action,
        "target_weight": target_weight,
        "inference_refs": [inf_id],
        "risk_check": f"{target_weight:.2%} <= {limit_for(code):.0%} 上限",
    }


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
    for code in relevant_codes:
        item = allocation_plan[code]
        action = classify_decision_action(item["current_holding"], item["target_shares"])
        if action is None:
            no_trade_decisions.append(_no_trade_entry(code, item, inf_id_by_code[code]))
            continue
        decision_id = f"D{len(decisions) + 1}"
        target_weight = declare_target_weight(code, item["target_shares"], account_value, market_data[code]["order_sizing_close"])
        decisions.append(_decision_entry(decision_id, code, action, inf_id_by_code[code], target_weight))
        decision_id_by_code[code] = decision_id
    return decisions, no_trade_decisions, decision_id_by_code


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
