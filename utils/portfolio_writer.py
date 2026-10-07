"""
持倉回寫

main.py 每次執行完 pipeline 後呼叫 roll_forward_portfolio()，把「今天實際執行
完交易之後」的持倉快照寫回 data/current_portfolio.json，讓明天的 pipeline
讀到正確的「目前持有」。沒有這一步，系統只能跑單日——見 market_data.py
MVP 簡化說明：load_current_holdings() 讀的是靜態快照，不會自己更新。
每天的快照也會另存一份到 data/portfolio_history/，供事後查核用。

FALLBACK_TO_CASH（Meta Agent 判定配置有關鍵缺陷、降級為 100% 現金）是特例：
這種情況下 allocation_plan 裡的數字是被否決掉的方案，不能拿來算持倉，
要用「今天成交均價把所有舊持股全部賣掉」重新算現金與持倉（見
compute_next_holdings/compute_next_cash 的 final_decision_status 分支）。

兩種價格分開用：買賣成交（持有成本 avg_cost、賣出換回的現金）一律用
「當日成交均價」（average_price），因為初賽官方規則規定當天交易的成交
價格用這個；帳戶淨值 account_value 則用「收盤價」算，因為官方 NAV 公式
明講是用收盤價（見 compute_next_account_value()）。這是兩件不同的事，
不能混用同一個價格。
"""

import json

from config import settings
from agents.allocator import SELL, calculate_transaction_fee
from agents.strategist import POSITION_TAG_FULL

FALLBACK_TO_CASH = "FALLBACK_TO_CASH"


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


def compute_next_cash(
    old_cash: float,
    old_holdings: dict,
    allocation_summary: dict,
    market_data: dict,
    final_decision_status: str,
) -> float:
    """算出今天執行完交易之後的現金餘額。"""

    if final_decision_status != FALLBACK_TO_CASH:
        return allocation_summary.get("final_cash", old_cash)

    # FALLBACK_TO_CASH：把舊持股全部用今天成交均價平倉，扣掉賣出的手續費+證交稅
    proceeds = 0.0
    fees = 0.0
    for code, holding in old_holdings.items():
        shares = holding.get("shares", 0)
        if shares <= 0:
            continue
        trade_value = shares * market_data.get(code, {}).get("average_price", 0.0)
        proceeds += trade_value
        fees += calculate_transaction_fee(SELL, trade_value)
    return old_cash + proceeds - fees


def compute_next_account_value(new_cash: float, new_holdings: dict, market_data: dict) -> float:
    """比賽官方 NAV 公式：現金 + Σ(持股數 x 收盤價)（target_shares 已經是「張數 x 1000」後的股數）。

    這裡故意用收盤價，不是成交均價——NAV 官方公式明講用收盤價，跟買賣
    成交當下用均價是兩回事（見模組文件開頭說明）。
    """

    holdings_value = sum(
        holding["shares"] * market_data.get(code, {}).get("close", 0.0) for code, holding in new_holdings.items()
    )
    return new_cash + holdings_value


def write_current_portfolio(date: str, new_holdings: dict, new_cash: float, new_account_value: float) -> dict:
    """寫回 data/current_portfolio.json，同時存一份歷史快照到 data/portfolio_history/。"""

    snapshot = {
        "_readme": f"由 utils/portfolio_writer.py 在 {date} 收盤後自動回寫，反映當天實際執行完交易的持倉。",
        "date": date,
        "account_value": round(new_account_value, 2),
        "cash": round(new_cash, 2),
        "holdings": new_holdings,
    }

    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )

    settings.PORTFOLIO_HISTORY_DIR.mkdir(parents=True, exist_ok=True)
    history_path = settings.PORTFOLIO_HISTORY_DIR / f"portfolio_{date}.json"
    history_path.write_text(json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8")

    return snapshot


def roll_forward_portfolio(final_state: dict, force: bool = False) -> dict:
    """從 pipeline 執行完的 final_state 算出明天要用的持倉快照，寫回硬碟並回傳。

    重複執行同一天的防呆：這個函式會把「今天執行完交易後」的結果直接覆寫
    current_portfolio.json，如果同一個日期不小心被執行第二次（cron 重跑、
    手動重複執行），第二次會把第一次「回寫後」的結果誤當成「今天交易前」的
    舊持股，等於把同一天的交易疊加執行兩次，帳目會算壞（這個 bug 在開發過程
    中真的發生過一次：同一天重跑了好幾次debug，帳戶淨值從 9.98 億跌到 2.7
    億，不是真的虧損，是重複交易疊加出來的假象）。force=True 才能跳過檢查。
    """

    date = final_state["date"]
    if not force and settings.CURRENT_PORTFOLIO_PATH.exists():
        existing = json.loads(settings.CURRENT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
        if existing.get("date") == date:
            raise PortfolioAlreadyRolledForwardError(
                f"data/current_portfolio.json 的日期已經是 {date}，代表這天已經回寫過一次持倉了。"
                "重複執行會把同一天的交易疊加算兩次。如果真的要覆蓋重跑（例如測試），"
                "呼叫 main.py 時加上 --force-rollover。"
            )

    old_holdings = final_state["current_holdings"]
    old_cash = final_state["current_cash"]
    allocation_plan = final_state["allocation_plan"]
    allocation_summary = final_state["allocation_summary"]
    market_data = final_state["market_data"]
    status = final_state["final_decision"]["final_decision"]["status"]
    signal_analysis = final_state.get("signal_analysis", {})

    new_holdings = compute_next_holdings(old_holdings, allocation_plan, market_data, status, signal_analysis)
    new_cash = compute_next_cash(old_cash, old_holdings, allocation_summary, market_data, status)
    new_account_value = compute_next_account_value(new_cash, new_holdings, market_data)

    return write_current_portfolio(final_state["date"], new_holdings, new_cash, new_account_value)
