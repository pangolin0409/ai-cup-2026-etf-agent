"""
D-Plan 送出前的驗證，兩層：官方 schema（結構）＋指南「會被拒收」但 schema 表達不了的規則（語意）。

語意層：引用鏈完整、持股覆蓋完整、委託符合官方公式、超賣、官方硬規則獨立覆核。
不做什麼：不修正內容，只列出所有問題後一次丟 DPlanValidationError。
上游：main.py；沒過就不寫檔。主辦方若釋出 verify_dplan.py，應再接進來對照。
"""

import json
from functools import lru_cache

from jsonschema import Draft202012Validator

from config import settings
from utils.rules.compliance_rules import check_cash_ratio, check_single_stock_limit, check_stock_count
from utils.dplan.common import ORDER_BUY, ORDER_SELL, DPlanValidationError
from utils.dplan.orders import official_target_shares
from utils.data.holdings_reconciliation import fetch_official_holdings
from utils.dplan.inference_narrator import FORBIDDEN_TERMS, KEEP, find_action_contradictions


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


def check_inference_conclusions_match_actions(dplan: dict) -> list[str]:
    """推論標題句（conclusion）的方向要跟引用它的決策一致：decisions 看 action，
    no_trade_decisions 是不動。標題句是程式組的，這裡是寫檔前最後一道關鍵字防線。"""

    action_by_inf_id = {}
    for decision in dplan["decisions"]:
        for ref in decision["inference_refs"]:
            action_by_inf_id[ref] = decision["action"]
    for no_trade in dplan["no_trade_decisions"]:
        for ref in no_trade["reason_refs"]:
            action_by_inf_id[ref] = KEEP

    problems = []
    for inference in dplan["inferences"]:
        action = action_by_inf_id.get(inference["inf_id"])
        if action is None or not inference.get("conclusion"):
            continue
        problems.extend(
            f"inference {inference['inf_id']}：{contradiction}"
            for contradiction in find_action_contradictions(inference["conclusion"], action)
        )
    return problems


def _public_texts(dplan: dict) -> list[tuple[str, str]]:
    """主辦方讀者會看到的敘述欄位：(位置, 文字)。"""

    market_view = dplan["market_view"]
    texts = [("market_view.logic", market_view.get("logic")), ("market_view.counter_evidence", market_view.get("counter_evidence"))]
    texts += [(f"observation {o['obs_id']}", o.get("statement")) for o in dplan["observations"]]
    for inference in dplan["inferences"]:
        texts += [(f"inference {inference['inf_id']}.{field}", inference.get(field)) for field in ("logic", "conclusion", "counter_evidence")]
    texts += [(f"no_trade_decision {n['ticker']}", n.get("reason")) for n in dplan["no_trade_decisions"]]
    return [(where, text) for where, text in texts if text]


def check_internal_terms(dplan: dict) -> list[str]:
    """敘述欄位不能有內部用語。LLM 寫的文字已在寫手端檢查過；這裡防的是程式直接搬進來、
    沒經過寫手的文字（例：Selector 選股理由原文曾漏進 no_trade_decisions.reason）。"""

    return [
        f"{where} 含內部用語 {terms}"
        for where, text in _public_texts(dplan)
        if (terms := [term for term in FORBIDDEN_TERMS if term in text])
    ]


def check_official_hard_rules(dplan: dict, allocation_plan: dict, allocation_summary: dict) -> list[str]:
    """現金區間、持股檔數、單股上限、現金比例。

    這裡是「獨立覆核」：上游 Compliance Checker 重試用完會降級成 FAIL_BUT_PROCEED
    （違規但放行），違規其實還在，送出前一定要自己再檢查一次官方硬規則。
    """

    problems = []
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
    return problems


def check_reference_chain(dplan: dict) -> list[str]:
    """每個引用都指到存在的上一層；委託股數是整張。"""

    source_ids = {s["source_id"] for s in dplan["sources"]}
    obs_ids = {o["obs_id"] for o in dplan["observations"]}
    inf_ids = {i["inf_id"] for i in dplan["inferences"]}
    decision_ids = {d["decision_id"] for d in dplan["decisions"]}
    problems = [
        f"observation {obs['obs_id']} 引用不存在的 source {ref}"
        for obs in dplan["observations"] for ref in obs["source_ref"] if ref not in source_ids
    ]
    problems += [f"market_view 引用不存在的 observation {ref}" for ref in dplan["market_view"]["basis_refs"] if ref not in obs_ids]
    problems += [
        f"inference {inf['inf_id']} 引用不存在的 observation {ref}"
        for inf in dplan["inferences"] for ref in inf["premise_refs"] if ref not in obs_ids
    ]
    problems += [
        f"decision {decision['decision_id']} 引用不存在的 inference {ref}"
        for decision in dplan["decisions"] for ref in decision["inference_refs"] if ref not in inf_ids
    ]
    problems += [
        f"no_trade_decision {no_trade['ticker']} 引用不存在的 inference {ref}"
        for no_trade in dplan["no_trade_decisions"] for ref in no_trade["reason_refs"] if ref not in inf_ids
    ]
    for order in dplan["orders"]:
        if order["decision_ref"] not in decision_ids:
            problems.append(f"order {order['ticker']} 引用不存在的 decision {order['decision_ref']}")
        if order["shares"] % settings.SHARES_PER_LOT != 0:
            problems.append(f"order {order['ticker']} 股數 {order['shares']} 不是 {settings.SHARES_PER_LOT} 的倍數")
    return problems


def check_holdings_coverage(dplan: dict, current_holdings: dict) -> list[str]:
    """每檔目前持股要出現在 decisions 或 no_trade_decisions 恰好一次。"""

    decision_tickers = {d["ticker"] for d in dplan["decisions"]}
    no_trade_tickers = {n["ticker"] for n in dplan["no_trade_decisions"]}
    problems = []
    duplicated = decision_tickers & no_trade_tickers
    if duplicated:
        problems.append(f"以下股票同時出現在 decisions 跟 no_trade_decisions：{sorted(duplicated)}")
    missing = set(current_holdings) - (decision_tickers | no_trade_tickers)
    if missing:
        problems.append(f"以下目前持股沒有出現在 decisions 或 no_trade_decisions：{sorted(missing)}")
    return problems


def check_oversell(dplan: dict, current_holdings: dict) -> list[str]:
    """指南 §⑥：賣出股數不得超過實際持有；資料包 void_reasons 有 oversell＝整批作廢。

    上限用 trade_date 對應的資料包庫存（utils/data/holdings_reconciliation.py），
    還沒匯入資料包時退回用自己的帳本。
    """

    official_holdings = fetch_official_holdings(dplan["trade_date"])
    holdings_shares = (
        dict(official_holdings)
        if official_holdings is not None
        else {code: h.get("shares", 0) for code, h in current_holdings.items()}
    )
    problems = []
    for order in dplan["orders"]:
        if order["side"] != ORDER_SELL:
            continue
        held = holdings_shares.get(order["ticker"], 0)
        if order["shares"] > held:
            problems.append(
                f"order {order['ticker']} 賣出 {order['shares']} 股，超過持有 {held} 股（C13 超賣，整份會被拒收）"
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

    先跑官方 schema（結構層），再做 schema 表達不了的語意檢查。全部檢查完才一次丟出，
    每次修正能看到全貌。有問題就丟 DPlanValidationError，呼叫端（main.py）不應該
    把沒過檢查的檔案寫到硬碟。
    """

    problems = check_official_schema(dplan)
    problems += check_official_hard_rules(dplan, allocation_plan, allocation_summary)
    problems += check_reference_chain(dplan)
    problems += check_holdings_coverage(dplan, current_holdings)
    problems += check_inference_conclusions_match_actions(dplan)
    problems += check_internal_terms(dplan)
    if market_data is not None and account_value:
        problems += check_orders_match_official_formula(dplan, current_holdings, market_data, account_value)
    problems += check_oversell(dplan, current_holdings)

    if problems:
        raise DPlanValidationError("D-Plan 驗證失敗，共 " + str(len(problems)) + " 項：\n" + "\n".join(problems))
