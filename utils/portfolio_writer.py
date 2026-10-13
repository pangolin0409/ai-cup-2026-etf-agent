"""
持倉回寫（結算）

把「T 日實際成交之後」的持倉快照寫回 data/current_portfolio.json，讓下一次
寫 D-Plan 讀到正確的「目前持有」。每天的快照也會另存一份到
data/portfolio_history/，供事後查核用。

兩個呼叫端共用同一套結算核心 settle_positions()：
- settle.py（正式流程）：T 收盤後用交易所公布的 T 日成交均價／收盤價結算
  main.py 在 T 開盤前留下的計畫紀錄。寫 D-Plan 與結算分兩次執行，因為
  T 開盤前 T 的均價根本還不存在（2026-10-12 發現原本一次跑完的設計，在
  正式時程下會用 T-1 收盤價當成交價回寫，帳本每天偏離主辦方結算）。
- roll_forward_portfolio()（實驗回放，run_shadow_b.py）：回放已收盤的日子，pipeline 跑完當場
  用 final_state 裡的 T 日價格結算。

現金一律依「實際成交」重算（成交股數 × 均價 ± 手續費／證交稅），不沿用
Allocator 的 final_cash 預估；當日沒有成交均價的股票委託視為未成交（指南⑥：
委託未必全部成交，例如個股當日無成交價）。

FALLBACK_TO_CASH（Meta Agent 判定配置有關鍵缺陷、降級為 100% 現金）是特例：
實驗回放的 roll_forward_portfolio() 把它換算成「舊持股全部賣出」（見
build_executed_plan()）。settle.py 不看這個狀態，只照實際繳交的 D-Plan
委託結算——主辦方執行的是 D-Plan 的 orders，不是我們內部的決策狀態。

兩種價格分開用：買賣成交（持有成本 avg_cost、賣出換回的現金）一律用
「當日成交均價」（average_price），因為初賽官方規則規定當天交易的成交
價格用這個；帳戶淨值 account_value 則用「收盤價」算，因為官方 NAV 公式
明講是用收盤價（見 compute_next_account_value()）。這是兩件不同的事，
不能混用同一個價格。
"""

import json

from config import settings
from agents.allocator import BUY, SELL, calculate_transaction_fee
from agents.strategist import POSITION_TAG_FULL

FALLBACK_TO_CASH = "FALLBACK_TO_CASH"
SETTLED_AS_EXECUTED = "SETTLED_AS_EXECUTED"  # executed_plan 已換算好實際成交，不再套用 FALLBACK 分支


class PortfolioAlreadyRolledForwardError(Exception):
    """同一個日期已經回寫過一次持倉，代表 main.py 被重複執行了。"""


def compute_next_holdings(
    old_holdings: dict,
    allocation_plan: dict,
    market_data: dict,
    final_decision_status: str,
    signal_analysis: dict | None = None,
) -> dict:
    """算出今天執行完交易之後的新持倉（shares / avg_cost / holding_days / position_tag）。

    持有成本用加權平均法：只有「買進」會改變 avg_cost，賣出（不管部分或全部）
    不改變剩餘部位的成本基礎，只減少股數。

    position_tag（2026-09-28新增，見agents/strategist.py換手率修正說明）：
    新進場（原本沒持股）一律reset成Full；還在持有的部位優先採用Strategist
    這一輪算出來的position_tag（已經處理過「超買trim過一次就變Half_Hold」
    這個轉換邏輯，見generate_signal_by_rules()／_ensure_position_tag()）；
    signal_analysis查不到才退回舊標籤或Full，這種情況理論上不該發生（每個
    在allocation_plan裡的code都該經過Strategist判斷），只是防呆。

    breakout_seen（2026-09-28再新增，處理邊界案例，見
    utils/state_manager.py HoldingInfo 的說明）：持久化邏輯跟position_tag
    完全對稱，新進場reset成False，還在持有的部位優先採用Strategist這一輪
    算出來的值。
    """

    if final_decision_status == FALLBACK_TO_CASH:
        return {}

    signal_analysis = signal_analysis or {}
    new_holdings: dict = {}
    for code, item in allocation_plan.items():
        target_shares = item["target_shares"]
        if target_shares <= 0:
            continue  # 賣光了（或本來就沒買），不留在持倉清單裡

        old_position = old_holdings.get(code, {})
        old_shares = old_position.get("shares", 0)
        old_avg_cost = old_position.get("avg_cost", 0.0)
        execution_price = market_data.get(code, {}).get("average_price", old_avg_cost)

        shares_bought = target_shares - old_shares
        if shares_bought > 0:
            old_cost_basis = old_shares * old_avg_cost
            new_cost_basis = shares_bought * execution_price
            new_avg_cost = (old_cost_basis + new_cost_basis) / target_shares
        else:
            new_avg_cost = old_avg_cost if old_shares > 0 else execution_price

        if old_shares > 0:
            position_tag = signal_analysis.get(code, {}).get(
                "position_tag", old_position.get("position_tag", POSITION_TAG_FULL)
            )
            breakout_seen = signal_analysis.get(code, {}).get(
                "breakout_seen", old_position.get("breakout_seen", False)
            )
        else:
            position_tag = POSITION_TAG_FULL  # 新進場一律從Full開始
            breakout_seen = False

        new_holdings[code] = {
            "shares": target_shares,
            "avg_cost": round(new_avg_cost, 2),
            "holding_days": old_position.get("holding_days", 0) + 1 if old_shares > 0 else 0,
            "position_tag": position_tag,
            "breakout_seen": breakout_seen,
        }
    return new_holdings


def build_executed_plan(
    old_holdings: dict, allocation_plan: dict, final_decision_status: str, average_prices: dict[str, float]
) -> tuple[dict, list[str]]:
    """把委託換算成「實際成交後」的目標股數，回傳 (executed_plan, 未成交代號)。

    - FALLBACK_TO_CASH：allocation_plan 是被否決的方案，改成每檔舊持股全部賣出。
    - 舊持股不在 allocation_plan 裡：沒有委託，維持原股數（不能當成賣光）。
    - 有委託但 T 日查不到成交均價：視為未成交，維持原股數。
    """

    if final_decision_status == FALLBACK_TO_CASH:
        planned_shares = {code: 0 for code in old_holdings}
    else:
        planned_shares = {code: item["target_shares"] for code, item in allocation_plan.items()}

    executed_plan: dict = {}
    unfilled_codes: list[str] = []
    for code in sorted(set(old_holdings) | set(planned_shares)):
        current_shares = old_holdings.get(code, {}).get("shares", 0)
        target_shares = planned_shares.get(code, current_shares)
        if target_shares != current_shares and code not in average_prices:
            unfilled_codes.append(code)
            target_shares = current_shares
        executed_plan[code] = {"target_shares": target_shares, "current_holding": current_shares}
    return executed_plan, unfilled_codes


def compute_cash_after_fills(old_cash: float, executed_plan: dict, average_prices: dict[str, float]) -> float:
    """成交後現金 = 原現金 − 買進金額 + 賣出金額 − 手續費 − 證交稅（價格用 T 日成交均價）。"""

    cash = old_cash
    for code, item in executed_plan.items():
        shares_traded = item["target_shares"] - item["current_holding"]
        if shares_traded == 0:
            continue
        trade_action = BUY if shares_traded > 0 else SELL
        trade_value = abs(shares_traded) * average_prices[code]
        cash += -trade_value if trade_action == BUY else trade_value
        cash -= calculate_transaction_fee(trade_action, trade_value)
    return cash


def compute_next_account_value(new_cash: float, new_holdings: dict, market_data: dict) -> float:
    """比賽官方 NAV 公式：現金 + Σ(持股數 x 收盤價)（target_shares 已經是「張數 x 1000」後的股數）。

    這裡故意用收盤價，不是成交均價——NAV 官方公式明講用收盤價，跟買賣
    成交當下用均價是兩回事（見模組文件開頭說明）。
    """

    holdings_value = sum(
        holding["shares"] * market_data.get(code, {}).get("close", 0.0) for code, holding in new_holdings.items()
    )
    return new_cash + holdings_value


def write_current_portfolio(
    date: str,
    new_holdings: dict,
    new_cash: float,
    new_account_value: float,
    closing_prices: dict[str, float] | None = None,
    datapack_summary: dict | None = None,
) -> dict:
    """寫回 data/current_portfolio.json，同時存一份歷史快照到 data/portfolio_history/。

    closing_prices：算淨值用的 T 日收盤價（只留持股），存進快照讓儀表板查歷史日期時
    不用重抓——TPEx 只給最新一天，事後抓不到上櫃股的歷史收盤價。
    """

    snapshot = {
        "_readme": f"由 utils/portfolio_writer.py 在 {date} 收盤後結算回寫，反映當天實際成交後的持倉。",
        "date": date,
        "account_value": round(new_account_value, 2),
        "cash": round(new_cash, 2),
        "holdings": new_holdings,
    }
    if closing_prices is not None:
        snapshot["closing_prices"] = {code: closing_prices[code] for code in new_holdings if code in closing_prices}
    if datapack_summary is not None:
        snapshot["datapack"] = datapack_summary  # 委託結果、官方合規紀錄、對帳差異，給儀表板顯示

    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    settings.PORTFOLIO_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    history_path = settings.PORTFOLIO_HISTORY_DIR / f"portfolio_{date}.json"
    history_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    return snapshot


def settle_positions(
    old_holdings: dict,
    old_cash: float,
    allocation_plan: dict,
    final_decision_status: str,
    signal_analysis: dict,
    settlement_prices: dict,
) -> tuple[dict, float, float, list[str]]:
    """結算核心，回傳 (新持倉, 新現金, 新淨值, 未成交代號)。

    settlement_prices：{代號: {"average_price": T 日成交均價或 None, "close": T 日收盤價}}。
    未成交的股票不採用 Strategist 這一輪的 position_tag／breakout_seen——那是
    「假設會成交」才成立的狀態轉換（例如超買減碼後標成 Half_Hold），沒成交就
    沿用舊標籤。
    """

    average_prices = {
        code: prices["average_price"]
        for code, prices in settlement_prices.items()
        if prices.get("average_price") is not None
    }
    executed_plan, unfilled_codes = build_executed_plan(
        old_holdings, allocation_plan, final_decision_status, average_prices
    )
    filled_signal_analysis = {code: signal for code, signal in signal_analysis.items() if code not in unfilled_codes}

    # executed_plan 已經把 FALLBACK_TO_CASH 換算成逐檔賣出，這裡照一般方案計算持倉
    new_holdings = compute_next_holdings(
        old_holdings, executed_plan, settlement_prices, SETTLED_AS_EXECUTED, filled_signal_analysis
    )
    new_cash = compute_cash_after_fills(old_cash, executed_plan, average_prices)
    new_account_value = compute_next_account_value(new_cash, new_holdings, settlement_prices)
    return new_holdings, new_cash, new_account_value, unfilled_codes


def ensure_not_already_settled(date: str, force: bool = False) -> None:
    """同一個日期已經結算過就拒絕（見 roll_forward_portfolio() 說明的真實事故）。"""

    if force or not settings.CURRENT_PORTFOLIO_PATH.exists():
        return
    existing = json.loads(settings.CURRENT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
    if existing.get("date") == date:
        raise PortfolioAlreadyRolledForwardError(
            f"data/current_portfolio.json 的日期已經是 {date}，代表這天已經回寫過一次持倉了。"
            "重複執行會把同一天的交易疊加算兩次。如果真的要覆蓋重跑（例如測試），加上 --force-rollover。"
        )


def roll_forward_portfolio(final_state: dict, force: bool = False) -> dict:
    """實驗回放用（run_shadow_b.py）：回放已收盤的日子，用 final_state 裡的 T 日價格當場結算並寫回硬碟。

    重複執行同一天的防呆：這個函式會把「今天執行完交易後」的結果直接覆寫
    current_portfolio.json，如果同一個日期不小心被執行第二次（cron 重跑、
    手動重複執行），第二次會把第一次「回寫後」的結果誤當成「今天交易前」的
    舊持股，等於把同一天的交易疊加執行兩次，帳目會算壞（這個 bug 在開發過程
    中真的發生過一次：同一天重跑了好幾次debug，帳戶淨值從 9.98 億跌到 2.7
    億，不是真的虧損，是重複交易疊加出來的假象）。force=True 才能跳過檢查。
    """

    date = final_state["date"]
    ensure_not_already_settled(date, force)

    settlement_prices = {
        code: {"average_price": indicators.get("average_price"), "close": indicators.get("close")}
        for code, indicators in final_state["market_data"].items()
    }
    new_holdings, new_cash, new_account_value, _ = settle_positions(
        final_state["current_holdings"],
        final_state["current_cash"],
        final_state["allocation_plan"],
        final_state["final_decision"]["final_decision"]["status"],
        final_state.get("signal_analysis", {}),
        settlement_prices,
    )
    closing_prices = {code: prices["close"] for code, prices in settlement_prices.items() if prices.get("close") is not None}
    return write_current_portfolio(date, new_holdings, new_cash, new_account_value, closing_prices)
