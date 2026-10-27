"""
「D-Plan 體檢」分頁的資料整理：寫完 D-Plan 當晚，看這份計畫的週轉、成本、集中度、硬規則，
以及到目前為止的淨值跟 0050 比。

不做什麼：不畫圖（dashboard/health.py）；只讀計畫紀錄與結算快照，不改任何檔案。
上游：計畫紀錄（data/[test/]plan_records/plan_<交易日>.json，main.py 寫）、結算快照（settle.py 寫）。
下游：dashboard/health.py。

數字都是「下單前估算」：成交價用計畫紀錄的參考收盤價（D-Plan 委託股數的同一份價格），
實際成交以隔天主辦方資料包為準。
"""

import math
from dataclasses import dataclass
from datetime import date as date_cls, timedelta
from pathlib import Path

import pandas as pd

from config import settings
from dashboard.data_access import ModePaths, read_json
from utils.runtime.trading_calendar import is_on_or_after_competition_start

TRADING_DAYS_PER_YEAR = 252
MIN_RETURNS_FOR_VOLATILITY = 5  # 少於 5 個日報酬，波動度、報酬波動比只顯示「樣本不足」
TOP_N_CONCENTRATION = 5
BENCHMARK_SYMBOL = "0050.TW"
BENCHMARK_LOOKBACK_DAYS = 10  # 基準日往前多抓幾天，遇到連假也找得到前一個收盤價
UNKNOWN_SECTOR = "未分類"
# 下單後權重是估算：扣掉成本後分母變小、參考價也不是成交價。2026-10-21 練習 2609 估 10.008%，
# 主辦方判定 0 違規。超出上限在這個範圍內標「貼上限」，不標違規
SINGLE_STOCK_ESTIMATE_TOLERANCE = 0.001
ARCHIVED_PRACTICE_DIR = "test_archive_1023"


@dataclass(frozen=True)
class PlanTrades:
    """一份計畫的買賣金額與交易成本（下單前估算）。"""

    nav_before: float
    buy_amount: float
    sell_amount: float
    fee: float
    tax: float

    @property
    def turnover(self) -> float:
        """單邊週轉率＝(買進金額＋賣出金額) ÷ 2 ÷ 下單前淨值。"""

        return (self.buy_amount + self.sell_amount) / 2 / self.nav_before if self.nav_before else 0.0

    @property
    def cost(self) -> float:
        return self.fee + self.tax


# ---------------------------------------------------------------------------
# 讀檔
# ---------------------------------------------------------------------------


def archived_practice_paths() -> ModePaths:
    """開賽前封存的練習資料（9/21–10/23）。"""

    root = settings.PROJECT_ROOT
    return ModePaths(data_dir=root / "data" / ARCHIVED_PRACTICE_DIR, reports_dir=root / "reports" / ARCHIVED_PRACTICE_DIR)


def list_plan_records(plan_records_dir: Path, official_only: bool) -> dict[str, dict]:
    """{交易日: 計畫紀錄}，由舊到新。official_only 時只留正賽開始日之後的。

    Args:
        plan_records_dir: data/[test/]plan_records 目錄。
        official_only: 正式模式要排除目錄裡留存的練習期紀錄。
    Returns:
        沒有目錄或沒有紀錄時回傳空 dict。
    """

    if not plan_records_dir.exists():
        return {}
    records = {}
    for path in sorted(plan_records_dir.glob("plan_*.json")):
        trade_date = path.stem.removeprefix("plan_")
        if official_only and not is_on_or_after_competition_start(trade_date):
            continue
        record = read_json(path)
        if record:
            records[trade_date] = record
    return records


# ---------------------------------------------------------------------------
# 週轉、成本、留倉
# ---------------------------------------------------------------------------


def nav_before_trades(record: dict) -> float:
    """下單前淨值＝現金＋Σ 持有股數 × 參考收盤價。查不到參考價的持股用成本價。"""

    closes = record.get("reference_closes") or {}
    holdings_value = sum(
        holding["shares"] * closes.get(code, holding.get("avg_cost") or 0.0)
        for code, holding in (record.get("current_holdings") or {}).items()
    )
    return record.get("current_cash", 0.0) + holdings_value


def summarize_trades(record: dict) -> PlanTrades:
    """買賣金額＝委託股數 × 參考收盤價；手續費雙邊收，證交稅只收賣方（settings 交易成本區）。"""

    closes = record.get("reference_closes") or {}
    buy_amount = sum(o["shares"] * closes.get(o["ticker"], 0.0) for o in record.get("orders", []) if o["side"] == "BUY")
    sell_amount = sum(o["shares"] * closes.get(o["ticker"], 0.0) for o in record.get("orders", []) if o["side"] == "SELL")
    fee = (buy_amount + sell_amount) * settings.BROKERAGE_FEE_RATE
    tax = sell_amount * settings.SECURITIES_TRANSACTION_TAX_RATE
    return PlanTrades(nav_before=nav_before_trades(record), buy_amount=buy_amount, sell_amount=sell_amount, fee=fee, tax=tax)


def build_trade_history(records: dict[str, dict]) -> pd.DataFrame:
    """每份計畫的週轉率、交易成本與累計成本（累計成本 ÷ 期初資金＝成本吃掉多少報酬）。"""

    rows = []
    for trade_date, record in records.items():
        trades = summarize_trades(record)
        rows.append({"交易日": trade_date, "週轉率": trades.turnover, "交易成本": trades.cost, "委託筆數": len(record.get("orders", []))})
    history = pd.DataFrame(rows, columns=["交易日", "週轉率", "交易成本", "委託筆數"])
    history["累計成本"] = history["交易成本"].cumsum()
    history["累計成本占期初資金"] = history["累計成本"] / settings.INITIAL_CAPITAL
    return history


def holding_day_stats(record: dict) -> dict:
    """下單前持股的平均持有天數，以及這份計畫要出清的持股平均持有了幾天。

    Returns:
        {"average_days": float | None, "sold_out_average_days": float | None, "sold_out_count": int}；
        沒有持股或沒有出清時對應值為 None。
    """

    holdings = record.get("current_holdings") or {}
    days = [holding.get("holding_days") or 0 for holding in holdings.values()]
    sold_out = [
        holdings[o["ticker"]].get("holding_days") or 0
        for o in record.get("orders", [])
        if o["side"] == "SELL" and o["ticker"] in holdings and o["shares"] >= holdings[o["ticker"]]["shares"]
    ]
    return {
        "average_days": sum(days) / len(days) if days else None,
        "sold_out_average_days": sum(sold_out) / len(sold_out) if sold_out else None,
        "sold_out_count": len(sold_out),
    }


# ---------------------------------------------------------------------------
# 下單後的部位：集中度與硬規則
# ---------------------------------------------------------------------------


def post_trade_position(record: dict) -> dict:
    """照計畫全部成交後的持股權重與現金比例（扣掉估算的交易成本）。

    Returns:
        {"weights": {代號: 權重}, "cash_ratio": float, "nav": float}
    """

    closes = record.get("reference_closes") or {}
    shares = {code: holding["shares"] for code, holding in (record.get("current_holdings") or {}).items()}
    for order in record.get("orders", []):
        signed = order["shares"] if order["side"] == "BUY" else -order["shares"]
        shares[order["ticker"]] = shares.get(order["ticker"], 0) + signed
    shares = {code: count for code, count in shares.items() if count > 0}

    trades = summarize_trades(record)
    cash_after = record.get("current_cash", 0.0) - trades.buy_amount + trades.sell_amount - trades.cost
    values = {code: count * closes.get(code, 0.0) for code, count in shares.items()}
    nav_after = cash_after + sum(values.values())
    if not nav_after:
        return {"weights": {}, "cash_ratio": 0.0, "nav": 0.0}
    return {"weights": {code: value / nav_after for code, value in values.items()}, "cash_ratio": cash_after / nav_after, "nav": nav_after}


def single_stock_limit(code: str) -> float:
    return settings.TSMC_ALLOCATION_LIMIT if code == settings.TSMC_STOCK_CODE else settings.OTHER_STOCK_ALLOCATION_LIMIT


def concentration(weights: dict[str, float], universe: dict) -> dict:
    """前 N 大合計、最大單股（含它的上限）、最大產業、有效檔數（1 ÷ Σ權重²）。"""

    if not weights:
        return {}
    ranked = sorted(weights.items(), key=lambda item: item[1], reverse=True)
    top_code, top_weight = ranked[0]
    sector_weights = sector_weights_after(weights, universe)
    sum_of_squares = sum(weight**2 for weight in weights.values())
    return {
        "top_n_weight": sum(weight for _, weight in ranked[:TOP_N_CONCENTRATION]),
        "top_stock": (top_code, top_weight, single_stock_limit(top_code)),
        "top_sector": (sector_weights.index[0], float(sector_weights.iloc[0])),
        "effective_count": 1 / sum_of_squares if sum_of_squares else 0.0,
    }


def sector_weights_after(weights: dict[str, float], universe: dict) -> pd.Series:
    """各產業合計權重，由大到小；產業別取官方 150 檔名單。"""

    sectors = pd.Series({code: universe.get(code, {}).get("sector") or UNKNOWN_SECTOR for code in weights})
    return pd.Series(weights).groupby(sectors).sum().sort_values(ascending=False)


def hard_rule_checks(position: dict) -> list[dict]:
    """比賽辦法的三條部位硬規則（檔數、現金、單股上限），套在下單後的估算部位上。

    Active Share 要比對主動 ETF 持股，看「合規追蹤」分頁，這裡不重算。

    Returns:
        每條一列 {"項目", "估算值", "門檻", "通過"}；通過是 True／False，單股貼上限（估算誤差內）是 None。
    """

    weights = position["weights"]
    over_limit = [
        f"{code} {weight:.2%}" for code, weight in weights.items() if weight > single_stock_limit(code) + SINGLE_STOCK_ESTIMATE_TOLERANCE
    ]
    near_limit = [
        f"{code} {weight:.2%}"
        for code, weight in weights.items()
        if single_stock_limit(code) < weight <= single_stock_limit(code) + SINGLE_STOCK_ESTIMATE_TOLERANCE
    ]
    count_ok = settings.SELECTOR_TARGET_MIN <= len(weights) <= settings.SELECTOR_TARGET_MAX
    cash_ok = 0 <= position["cash_ratio"] < settings.CASH_RATIO_MAX
    return [
        {"項目": "持股檔數", "估算值": f"{len(weights)} 檔", "門檻": f"{settings.SELECTOR_TARGET_MIN}–{settings.SELECTOR_TARGET_MAX} 檔", "通過": count_ok},
        {"項目": "現金比例", "估算值": f"{position['cash_ratio']:.2%}", "門檻": f"0 ≤ 現金 < {settings.CASH_RATIO_MAX:.0%}", "通過": cash_ok},
        {
            "項目": "單股上限",
            "估算值": "、".join(over_limit + near_limit) or "全部在上限內",
            "門檻": f"{settings.TSMC_STOCK_CODE} ≤ {settings.TSMC_ALLOCATION_LIMIT:.0%}，其他 ≤ {settings.OTHER_STOCK_ALLOCATION_LIMIT:.0%}",
            "通過": False if over_limit else (None if near_limit else True),
        },
    ]


# ---------------------------------------------------------------------------
# 淨值 vs 0050
# ---------------------------------------------------------------------------


def fetch_benchmark_closes(first_nav_date: str, last_nav_date: str) -> tuple[pd.Series, str | None]:
    """0050 還原收盤價（含配息），只拿來比較、不參與任何下單計算。

    Returns:
        (以日期為索引的收盤價, 錯誤說明)；抓不到時回傳空序列和原因，畫面照常顯示我方數字。
    """

    import yfinance as yf

    start = (date_cls.fromisoformat(first_nav_date) - timedelta(days=BENCHMARK_LOOKBACK_DAYS)).isoformat()
    end = (date_cls.fromisoformat(last_nav_date) + timedelta(days=1)).isoformat()
    try:
        history = yf.download(BENCHMARK_SYMBOL, start=start, end=end, auto_adjust=True, progress=False)
    except Exception as error:  # noqa: BLE001 - 比較用的外部資料，失敗要顯示原因、不中斷儀表板
        return pd.Series(dtype=float), f"yfinance 抓 {BENCHMARK_SYMBOL} 失敗：{error}"
    if history.empty:
        return pd.Series(dtype=float), f"yfinance 沒有回傳 {BENCHMARK_SYMBOL} {start}～{end} 的資料"
    closes = history["Close"].squeeze("columns") if isinstance(history["Close"], pd.DataFrame) else history["Close"]
    closes.index = pd.to_datetime(closes.index).tz_localize(None).normalize()
    return closes.dropna(), None


def compare_with_benchmark(nav: pd.DataFrame, benchmark_closes: pd.Series) -> pd.DataFrame:
    """逐日累積報酬：我方相對期初資金，0050 相對第一個結算日的前一個收盤價（同一個起跑點）。

    Args:
        nav: dashboard.data_access.load_nav_history() 的輸出（date、account_value、cumulative_return）。
        benchmark_closes: fetch_benchmark_closes() 的收盤價。
    Returns:
        欄位 date、我方、0050、超額報酬；0050 缺值的日期留 NaN。
    """

    comparison = pd.DataFrame({"date": nav["date"], "我方": nav["cumulative_return"]})
    earlier = benchmark_closes[benchmark_closes.index < nav["date"].iloc[0]] if not nav.empty else benchmark_closes
    if earlier.empty:
        comparison["0050"] = float("nan")
    else:
        base_close = earlier.iloc[-1]
        comparison["0050"] = comparison["date"].map(benchmark_closes / base_close - 1)
    comparison["超額報酬"] = comparison["我方"] - comparison["0050"]
    return comparison.reset_index(drop=True)


def risk_stats(cumulative_returns: pd.Series) -> dict:
    """年化波動度、報酬波動比（不扣無風險利率的夏普值）、最大回撤（官方同分時比這個）。

    Args:
        cumulative_returns: 逐日累積報酬（0.05＝+5%），第一筆是相對起跑點的報酬。
    Returns:
        {"volatility", "return_to_volatility", "max_drawdown"}；日報酬不足
        MIN_RETURNS_FOR_VOLATILITY 筆時前兩項為 None。
    """

    wealth = pd.concat([pd.Series([1.0]), 1 + cumulative_returns.dropna()], ignore_index=True)
    daily_returns = wealth.pct_change().dropna()
    running_peak = wealth.cummax()
    max_drawdown = float((1 - wealth / running_peak).max())
    if len(daily_returns) < MIN_RETURNS_FOR_VOLATILITY:
        return {"volatility": None, "return_to_volatility": None, "max_drawdown": max_drawdown}

    volatility = float(daily_returns.std() * math.sqrt(TRADING_DAYS_PER_YEAR))
    annualized_mean = float(daily_returns.mean() * TRADING_DAYS_PER_YEAR)
    return {
        "volatility": volatility,
        "return_to_volatility": annualized_mean / volatility if volatility else None,
        "max_drawdown": max_drawdown,
    }
