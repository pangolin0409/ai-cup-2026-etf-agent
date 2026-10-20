"""T 日收盤後結算（settle.py 用）

main.py 在 T 開盤前寫 D-Plan，同時留下一份計畫紀錄（save_plan_record()）；
T 收盤後 settle.py 讀這份紀錄，抓交易所公布的 T 日成交均價／收盤價，照
「實際繳交的 D-Plan 委託」結算持倉（見 utils/settle/portfolio_writer.py
settle_positions()）。

結算依據是 D-Plan 的 orders，不是 allocation_plan：主辦方執行的是我們繳交的
委託。D-Plan 沒寫出來（驗證沒過）就等於沒有任何委託，持股原封不動。
"""

import json

from config import settings
from utils.data import tpex_data, twse_data
from utils.data.exchange_common import ExchangeFetchError
from utils.data.official_universe import load_official_stock_universe
from utils.runtime.trading_calendar import previous_trading_day

ORDER_SIDE_SELL = "SELL"
SUBMITTED_ORDERS = "SUBMITTED_ORDERS"  # 結算狀態：照繳交的委託執行，不套用 FALLBACK_TO_CASH 換算


class SettlementError(Exception):
    """結算前置條件不成立（沒有計畫紀錄、持倉日期對不上、T 日資料還沒公布）。"""


def plan_record_path(date: str):
    return settings.PLAN_RECORDS_DIR / f"plan_{date}.json"


def build_plan_record(final_state: dict, portfolio_date: str, dplan: dict | None) -> dict:
    """只留結算需要的欄位，不存整份 final_state（太大，而且大部分跟結算無關）。

    reference_closes 存前日收盤價：T 日某檔股票沒有收盤價（停牌、無成交）時，
    結算淨值退回用它，不能把那檔市值算成 0。
    """

    market_data = final_state.get("market_data", {})
    signal_analysis = final_state.get("signal_analysis", {})
    return {
        "date": final_state["date"],
        "portfolio_date": portfolio_date,
        "current_cash": final_state["current_cash"],
        "current_holdings": final_state["current_holdings"],
        "orders": dplan["orders"] if dplan else [],
        "dplan_submitted": dplan is not None,
        "signal_analysis": {
            code: {key: signal[key] for key in ("position_tag", "breakout_seen") if key in signal}
            for code, signal in signal_analysis.items()
        },
        "reference_closes": {
            code: indicators["order_sizing_close"]
            for code, indicators in market_data.items()
            if isinstance(indicators, dict) and "order_sizing_close" in indicators
        },
    }


def save_plan_record(record: dict) -> None:
    settings.PLAN_RECORDS_DIR.mkdir(parents=True, exist_ok=True)
    plan_record_path(record["date"]).write_text(json.dumps(record, ensure_ascii=False, indent=2), encoding="utf-8")


def load_plan_record(date: str) -> dict:
    path = plan_record_path(date)
    if not path.exists():
        raise SettlementError(f"找不到 {date} 的計畫紀錄（{path}），請先執行 main.py --date {date} 寫 D-Plan。")
    return json.loads(path.read_text(encoding="utf-8"))


def build_target_plan_from_orders(current_holdings: dict, orders: list[dict]) -> dict:
    """D-Plan 委託換算成 {代號: {target_shares, current_holding}}，餵給 settle_positions()。"""

    target_plan: dict = {}
    for order in orders:
        code = order["ticker"]
        current_shares = current_holdings.get(code, {}).get("shares", 0)
        signed_shares = -order["shares"] if order["side"] == ORDER_SIDE_SELL else order["shares"]
        target_plan[code] = {"target_shares": current_shares + signed_shares, "current_holding": current_shares}
    return target_plan


def _fetch_exchange_prices(date: str, listed_codes: list[str], otc_codes: list[str]) -> tuple[dict, dict]:
    """回傳 (收盤價, 成交均價)；收盤行情整份查不到就拒絕結算。

    均價查不到的股票不在結果裡，代表當天無成交（停牌），結算當成未成交。
    連線失敗不能這樣處理：成交了卻記成未成交，成本價會算錯，所以丟 ExchangeFetchError。
    """

    listed_closes = twse_data.load_closing_prices(date) if listed_codes else {}
    otc_closes = tpex_data.load_closing_prices(date) if otc_codes else {}
    if listed_codes and not listed_closes:
        raise SettlementError(f"TWSE 查不到 {date} 的收盤行情（還沒收盤／還沒公布，或這天休市），先不要結算。")
    if otc_codes and not otc_closes:
        raise SettlementError(f"TPEx 最新收盤行情不是 {date}（還沒公布，或這天休市），先不要結算。")

    average_prices = twse_data.load_average_prices(listed_codes, date) if listed_codes else {}
    average_prices.update(tpex_data.load_average_prices(otc_codes, expected_date=date) if otc_codes else {})
    return {**listed_closes, **otc_closes}, average_prices


def fetch_settlement_prices(date: str, codes: list[str], reference_closes: dict[str, float]) -> tuple[dict, list[str]]:
    """抓 T 日官方成交均價與收盤價，回傳 ({代號: {average_price, close}}, 警告訊息)。

    上市：均價用 STOCK_DAY + 盤後定價（twse_data.load_average_prices），收盤價用
    MI_INDEX。上櫃：TPEx 只給最新一天，指定 expected_date 核對日期。

    兩個交易所的收盤行情都查不到 T 日資料時直接拒絕結算——多半是還沒收盤或
    還沒公布，這時候結算會把所有委託都當成未成交，帳本就壞了。交易所連線失敗
    也一樣拒絕。
    """

    official_universe = load_official_stock_universe()
    otc_codes = [c for c in codes if official_universe.get(c, {}).get("market_type") == "上櫃"]
    listed_codes = [c for c in codes if c not in otc_codes]
    try:
        closing_prices, average_prices = _fetch_exchange_prices(date, listed_codes, otc_codes)
    except ExchangeFetchError as exc:
        raise SettlementError(f"交易所連線失敗，先不要結算（稍後重跑）：{exc}") from exc

    warnings: list[str] = []
    settlement_prices: dict = {}
    for code in codes:
        close = closing_prices.get(code)
        if close is None:
            close = reference_closes.get(code)
            if close is None:
                raise SettlementError(f"{code}: {date} 收盤價和前日收盤價都查不到，無法計算淨值。")
            warnings.append(f"{code}: 查不到 {date} 收盤價（可能停牌／無成交），淨值暫用前日收盤價 {close}")
        settlement_prices[code] = {"average_price": average_prices.get(code), "close": close}
    return settlement_prices, warnings


def ensure_portfolio_settled_for_plan(portfolio: dict, date: str) -> None:
    """寫 T 日 D-Plan 前，持倉必須剛好結算到 T 的前一個交易日。

    - 持倉日期 ≥ T：T 已經結算過，再寫 T 的 D-Plan 會拿「T 收盤後」的持倉下單。
    - 有持股但日期早於 T-1：漏跑了 settle.py，持倉是舊的，算出來的賣單可能超賣（C13）。
    - 完全沒有持股（比賽第一天只有現金）：沒有可以對不上的部位，直接放行。
    """

    portfolio_date = portfolio.get("date") or ""
    if portfolio_date >= date:
        raise SettlementError(
            f"持倉已經結算到 {portfolio_date}，不能再寫 {date} 的 D-Plan（會用收盤後的持倉下單）。"
        )
    expected_date = previous_trading_day(date)
    if portfolio.get("holdings") and portfolio_date != expected_date:
        raise SettlementError(
            f"持倉只結算到 {portfolio_date}，寫 {date} 的 D-Plan 前要先結算到 {expected_date}："
            f"python settle.py --date {expected_date}"
        )
