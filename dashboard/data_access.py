"""儀表板的資料層：只讀檔案、不寫任何東西，也不依賴 Streamlit。

刻意跟畫面（dashboard/app.py）分開：這裡的函式可以單獨測試，日後要改成
Vue 前端時，這一層直接包成 API 就能沿用，不用重寫一次讀檔邏輯。

練習／正式分開：config/settings.py 在 import 時就依環境變數決定資料目錄，
儀表板要在同一個畫面切換兩種模式，所以這裡自己組路徑，不讀 settings 裡已經
被決定好的 CURRENT_PORTFOLIO_PATH 之類的值。
"""

import json
from dataclasses import dataclass
from datetime import date as date_cls, datetime, time, timedelta
from pathlib import Path

import pandas as pd

from config import settings
from utils.data import tpex_data, twse_data
from utils.data.exchange_common import ExchangeFetchError
from utils.runtime.report_paths import find_dplan_files
from utils.runtime.trading_calendar import (
    is_on_or_after_competition_start,
    is_trading_day,
    next_trading_day,
    previous_trading_day,
)

MODE_OFFICIAL = "正式"
MODE_PRACTICE = "練習"
MODE_SUBDIRS = {MODE_OFFICIAL: None, MODE_PRACTICE: "test"}  # 練習＝TEST_MODE 的子目錄

SHARES_PER_LOT = 1000
# 練習：自己模擬結算，要等盤後定價交易（14:00–14:30）結束、交易所公布當日資料之後
SETTLEMENT_EARLIEST_TIME = time(14, 30)
# 正式：主辦方資料包大約 19:00 產生（規格書範例 generated_at 18:58）
DATAPACK_EARLIEST_TIME = time(19, 0)

ORDER_OUTCOME_LABELS = {"executed": "已成交", "voided": "整批作廢", "none": "未繳交", "unknown": "尚未判定"}
VOID_REASON_LABELS = {
    "insufficient_funds": "資金不足",
    "oversell": "賣出股數超過持股",
    "no_price": "委託標的缺當日成交均價",
    "compliance_fail": "合規檢查未通過（持股檔數／標的池／現金部位／加碼個股權重）",
    "dplan_reference_chain": "D-Plan 引用鏈不完整",
    "dplan_decision_coverage": "D-Plan 決策覆蓋不完整",
    "dplan_round_lot": "委託非整股",
}

PRICE_SOURCE_SNAPSHOT = "結算快照"
PRICE_SOURCE_TWSE = "TWSE"
PRICE_SOURCE_TPEX = "TPEx"
PRICE_SOURCE_YFINANCE = "yfinance（僅供顯示）"
YFINANCE_LOOKBACK_DAYS = 10


@dataclass(frozen=True)
class ModePaths:
    data_dir: Path
    reports_dir: Path

    @property
    def history_dir(self) -> Path:
        return self.data_dir / "portfolio_history"

    @property
    def plan_records_dir(self) -> Path:
        return self.data_dir / "plan_records"


def paths_for(mode: str) -> ModePaths:
    subdir = MODE_SUBDIRS[mode]
    data_dir = settings.PROJECT_ROOT / "data"
    reports_dir = settings.PROJECT_ROOT / "reports"
    if subdir:
        data_dir, reports_dir = data_dir / subdir, reports_dir / subdir
    return ModePaths(data_dir=data_dir, reports_dir=reports_dir)


def _read_json(path: Path):
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 持倉快照與淨值
# ---------------------------------------------------------------------------


def list_snapshot_dates(paths: ModePaths, mode: str) -> list[str]:
    """有結算快照的日期（由舊到新）。正式模式只列正賽開始日之後——正式目錄裡
    留著練習期的快照當存檔，不能混進正賽的淨值走勢。"""

    if not paths.history_dir.exists():
        return []
    dates = sorted(path.stem.removeprefix("portfolio_") for path in paths.history_dir.glob("portfolio_*.json"))
    if mode == MODE_OFFICIAL:
        dates = [d for d in dates if is_on_or_after_competition_start(d)]
    return dates


def load_snapshot(paths: ModePaths, date: str) -> dict | None:
    return _read_json(paths.history_dir / f"portfolio_{date}.json")


def load_nav_history(paths: ModePaths, mode: str) -> pd.DataFrame:
    """每個結算日的淨值、現金比例、單日報酬、累積報酬（相對期初資金）。"""

    rows = []
    for date in list_snapshot_dates(paths, mode):
        snapshot = load_snapshot(paths, date) or {}
        account_value = snapshot.get("account_value")
        if not account_value:
            continue
        rows.append(
            {
                "date": pd.Timestamp(date),
                "account_value": account_value,
                "cash": snapshot.get("cash", 0.0),
                "holding_count": len(snapshot.get("holdings", {})),
            }
        )
    nav = pd.DataFrame(rows, columns=["date", "account_value", "cash", "holding_count"])
    if nav.empty:
        return nav
    nav["cash_ratio"] = nav["cash"] / nav["account_value"]
    nav["daily_return"] = nav["account_value"].pct_change()
    nav["cumulative_return"] = nav["account_value"] / settings.INITIAL_CAPITAL - 1
    return nav


# ---------------------------------------------------------------------------
# 收盤價（顯示用）
# ---------------------------------------------------------------------------


def _fetch_yfinance_closes(date: str, codes: list[str], universe: dict) -> dict[str, float]:
    """交易所查不到（例如上櫃股的歷史日期）才用 yfinance，只拿來顯示，不參與任何計算。"""

    if not codes:
        return {}
    import yfinance as yf

    symbol_by_code = {
        code: f"{code}.TWO" if universe.get(code, {}).get("market_type") == "上櫃" else f"{code}.TW" for code in codes
    }
    start = (date_cls.fromisoformat(date) - timedelta(days=YFINANCE_LOOKBACK_DAYS)).isoformat()
    end = (date_cls.fromisoformat(date) + timedelta(days=1)).isoformat()
    try:
        history = yf.download(
            list(symbol_by_code.values()), start=start, end=end, auto_adjust=False, progress=False, group_by="ticker"
        )
    except Exception:  # noqa: BLE001 - 顯示用的備援資料，失敗就留空
        return {}

    closes: dict[str, float] = {}
    target = pd.Timestamp(date)
    for code, symbol in symbol_by_code.items():
        try:
            close_series = history[symbol]["Close"].dropna()
        except KeyError:
            continue
        if target in close_series.index:
            closes[code] = round(float(close_series.loc[target]), 2)
    return closes


def fetch_closing_prices(date: str, codes: list[str], universe: dict) -> dict[str, tuple[float, str]]:
    """指定日期的收盤價與出處：{代號: (收盤價, 出處)}。上市 TWSE、上櫃 TPEx（只有最新一天），
    其餘退回 yfinance。交易所連線失敗也退回 yfinance，出處欄會顯示 yfinance。"""

    listed = [c for c in codes if universe.get(c, {}).get("market_type") != "上櫃"]
    otc = [c for c in codes if c not in listed]

    prices: dict[str, tuple[float, str]] = {}
    exchanges = (
        (listed, twse_data.load_closing_prices, PRICE_SOURCE_TWSE),
        (otc, tpex_data.load_closing_prices, PRICE_SOURCE_TPEX),
    )
    for market_codes, loader, source in exchanges:
        if not market_codes:
            continue
        try:
            exchange_closes = loader(date)
        except ExchangeFetchError:
            continue  # 降級結果以出處欄呈現，儀表板沒有事件檔可寫
        prices.update({code: (close, source) for code, close in exchange_closes.items() if code in market_codes})

    missing = [c for c in codes if c not in prices]
    for code, close in _fetch_yfinance_closes(date, missing, universe).items():
        prices[code] = (close, PRICE_SOURCE_YFINANCE)
    return prices


def resolve_closing_prices(snapshot: dict, fetched: dict[str, tuple[float, str]]) -> dict[str, tuple[float, str]]:
    """結算快照裡有存收盤價就優先用（跟淨值同一份數字），沒有才用即時抓的。"""

    resolved = dict(fetched)
    for code, close in (snapshot.get("closing_prices") or {}).items():
        resolved[code] = (close, PRICE_SOURCE_SNAPSHOT)
    return resolved


# ---------------------------------------------------------------------------
# 持股明細
# ---------------------------------------------------------------------------

HOLDINGS_COLUMNS = [
    "代號", "名稱", "產業", "張數", "成本均價", "收盤價", "漲跌%", "市值", "權重", "未實現損益", "損益%", "持有天數", "價格來源",
]


def build_holdings_table(
    snapshot: dict,
    closes: dict[str, tuple[float, str]],
    previous_closes: dict[str, tuple[float, str]],
    universe: dict,
) -> pd.DataFrame:
    """類似 ETF 持股明細：依權重由大到小。查不到收盤價的欄位留空，不用成本價假裝。"""

    account_value = snapshot.get("account_value") or 0.0
    rows = []
    for code, holding in snapshot.get("holdings", {}).items():
        shares = holding.get("shares", 0)
        avg_cost = holding.get("avg_cost")
        close, source = closes.get(code, (None, ""))
        previous_close = previous_closes.get(code, (None, ""))[0]

        market_value = shares * close if close is not None else None
        daily_change = close / previous_close - 1 if close is not None and previous_close else None
        unrealized = (close - avg_cost) * shares if close is not None and avg_cost else None
        unrealized_pct = close / avg_cost - 1 if close is not None and avg_cost else None
        rows.append(
            {
                "代號": code,
                "名稱": universe.get(code, {}).get("name", ""),
                "產業": universe.get(code, {}).get("sector", "") or "未分類",
                "張數": shares / SHARES_PER_LOT,
                "成本均價": avg_cost,
                "收盤價": close,
                "漲跌%": daily_change,
                "市值": market_value,
                "權重": market_value / account_value if market_value is not None and account_value else None,
                "未實現損益": unrealized,
                "損益%": unrealized_pct,
                "持有天數": holding.get("holding_days"),
                "價格來源": source,
            }
        )
    table = pd.DataFrame(rows, columns=HOLDINGS_COLUMNS)
    return table.sort_values("權重", ascending=False, na_position="last").reset_index(drop=True)


def sector_weights(holdings_table: pd.DataFrame, cash: float, account_value: float) -> pd.DataFrame:
    """產業分布（含現金），權重由大到小。"""

    by_sector = holdings_table.groupby("產業", as_index=False)["權重"].sum()
    if account_value:
        by_sector = pd.concat([by_sector, pd.DataFrame([{"產業": "現金", "權重": cash / account_value}])])
    return by_sector.sort_values("權重", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# D-Plan 與合規追蹤
# ---------------------------------------------------------------------------


def load_dplan(paths: ModePaths, date: str) -> dict | None:
    """date 當天繳交的 D-Plan（reports/{作業日}/D-Plan_<team>_<date>.json，team_id 不限）。"""

    matches = find_dplan_files(paths.reports_dir, date)
    return _read_json(matches[-1]) if matches else None


def load_trackers(paths: ModePaths, mode: str) -> dict:
    """三個跨日追蹤器的原始紀錄。正式模式只算正賽開始日之後（跟主程式的計數一致）。"""

    warning_log = _read_json(paths.data_dir / "warning_log.json") or []
    memory = _read_json(paths.data_dir / "memory_store.json") or {}  # 跨天記憶庫（ADR-0012）
    streak = memory.get("portfolio", {}).get("active_share_streak") or {"consecutive_fail_days": 0, "last_date": None}
    overage = {
        code: {"over_since": entry["over_limit_since"]}
        for code, entry in memory.get("stocks", {}).items()
        if entry.get("over_limit_since")
    }

    if mode == MODE_OFFICIAL:
        warning_log = [entry for entry in warning_log if is_on_or_after_competition_start(entry["date"])]
        if not streak.get("last_date") or not is_on_or_after_competition_start(streak["last_date"]):
            streak = {"consecutive_fail_days": 0, "last_date": None}
        overage = {c: e for c, e in overage.items() if is_on_or_after_competition_start(e["over_since"])}
    return {"warning_log": warning_log, "active_share_streak": streak, "overage": overage}


# ---------------------------------------------------------------------------
# 今天該做什麼
# ---------------------------------------------------------------------------


def describe_order_outcome(datapack_summary: dict) -> tuple[str, str]:
    """資料包摘要裡的 prev_day_orders → (等級, 說明)；等級是 success／error／warning／info。"""

    orders = datapack_summary.get("prev_day_orders") or {}
    outcome = orders.get("outcome")
    label = ORDER_OUTCOME_LABELS.get(outcome, outcome or "未知")
    if outcome == "voided":
        reasons = "、".join(VOID_REASON_LABELS.get(r, r) for r in orders.get("void_reasons") or [])
        return "error", f"這天的委託{label}：{reasons}"
    if outcome == "none":
        return "warning", f"這天{label}，沒有任何委託"
    if outcome == "executed":
        excluded = orders.get("excluded_codes") or []
        suffix = f"；未成交（缺成交均價）：{'、'.join(excluded)}" if excluded else ""
        return "success", f"這天的委託{label}{suffix}"
    return "info", f"委託結果：{label}"


def settle_command(mode: str, date: str) -> str:
    if mode == MODE_PRACTICE:
        return f"TEST_MODE=true python settle.py --date {date}"
    return "下載資料包後：python settle.py --datapack <檔案>"


def next_action(paths: ModePaths, now: datetime, mode: str = MODE_OFFICIAL) -> str:
    """依「最後結算日」與「已寫好的計畫紀錄」提示下一步（晚上寫 D-Plan、隔天收盤後結算）。

    正式模式的結算是匯入主辦方資料包（約 19:00 產生），練習模式是自己模擬（14:30 後）。
    """

    portfolio = _read_json(paths.data_dir / "current_portfolio.json") or {}
    settled_through = portfolio.get("date") or ""
    today = now.date().isoformat()

    planned_dates = sorted(
        path.stem.removeprefix("plan_") for path in paths.plan_records_dir.glob("plan_*.json")
    ) if paths.plan_records_dir.exists() else []
    unsettled = [d for d in planned_dates if d > settled_through and d <= today]

    if unsettled:
        target = unsettled[0]
        earliest = SETTLEMENT_EARLIEST_TIME if mode == MODE_PRACTICE else DATAPACK_EARLIEST_TIME
        if target == today and now.time() < earliest:
            return f"{target} 的 D-Plan 已寫好，等今天 {earliest:%H:%M} 後結算：{settle_command(mode, target)}"
        return f"待結算 {target}：{settle_command(mode, target)}"

    if not settled_through:
        target = today if is_trading_day(today) and now.time() < time(9, 0) else next_trading_day(today)
    else:
        target = next_trading_day(settled_through)
    if target in planned_dates:
        return f"{target} 的 D-Plan 已寫好，等 {target} 收盤後結算。"
    if settled_through and settled_through != previous_trading_day(target):
        return f"持倉只結算到 {settled_through}，中間有交易日沒結算，請先確認帳本。"
    prefix = "TEST_MODE=true " if mode == MODE_PRACTICE else ""
    return f"下一步：寫 {target} 的 D-Plan：{prefix}python main.py --date {target}"


# ---------------------------------------------------------------------------
# 交易理由：順著 D-Plan 的引用鏈（委託 → 決策 → 推論 → 事實 → 來源）往回讀
# ---------------------------------------------------------------------------

ACTION_LABELS = {"BUY": "新買", "ADD": "加碼", "TRIM": "減碼", "SELL_ALL": "出清"}
NO_TRADE_LABEL = "不動"
DECISION_TABLE_COLUMNS = ["代號", "名稱", "動作", "張數變化", "目標權重"]


def build_decision_table(dplan: dict, universe: dict, include_no_trade: bool) -> pd.DataFrame:
    """當天的交易清單（依動作分組：出清、減碼、加碼、新買），可選擇附上不動的持股。"""

    order_by_decision = {order["decision_ref"]: order for order in dplan["orders"]}
    rows = []
    for decision in dplan["decisions"]:
        order = order_by_decision.get(decision["decision_id"])
        lots = 0 if order is None else order["shares"] / SHARES_PER_LOT * (1 if order["side"] == "BUY" else -1)
        rows.append(
            {
                "代號": decision["ticker"],
                "名稱": universe.get(decision["ticker"], {}).get("name", ""),
                "動作": ACTION_LABELS.get(decision["action"], decision["action"]),
                "張數變化": lots,
                "目標權重": decision["target_weight"],
            }
        )
    if include_no_trade:
        for item in dplan["no_trade_decisions"]:
            rows.append(
                {
                    "代號": item["ticker"],
                    "名稱": universe.get(item["ticker"], {}).get("name", ""),
                    "動作": NO_TRADE_LABEL,
                    "張數變化": 0,
                    "目標權重": None,
                }
            )
    action_order = {label: i for i, label in enumerate(["出清", "減碼", "加碼", "新買", NO_TRADE_LABEL])}
    table = pd.DataFrame(rows, columns=DECISION_TABLE_COLUMNS)
    if table.empty:
        return table
    table["_order"] = table["動作"].map(action_order)
    return table.sort_values(["_order", "代號"]).drop(columns="_order").reset_index(drop=True)


def split_inference_text(inference: dict) -> tuple[str | None, str]:
    """(標題句, 說明)。2026-10-14 起標題句（今日做什麼、主要原因）放在 conclusion，logic 是 LLM 寫的說明；
    LLM 沒通過、退回模板時 logic 開頭就是標題句，拿掉避免重複顯示。舊檔沒有 conclusion 就整段當說明。"""

    conclusion = inference.get("conclusion")
    logic = inference.get("logic", "")
    if conclusion and logic.startswith(conclusion):
        logic = logic[len(conclusion):]
    return conclusion, logic


def build_reasoning_chain(dplan: dict, ticker: str) -> dict | None:
    """某檔股票當天的完整理由：決策（或不動）→ 推論 → 依據的事實 → 資料來源。

    Returns:
        {"action", "decision", "order", "no_trade_reason", "inferences": [...], "sources": [...]}，
        這檔不在當天 D-Plan 裡回傳 None。來源去重、依 source_id 排序。
    """

    observations = {o["obs_id"]: o for o in dplan["observations"]}
    sources = {s["source_id"]: s for s in dplan["sources"]}
    inferences = {i["inf_id"]: i for i in dplan["inferences"]}

    decision = next((d for d in dplan["decisions"] if d["ticker"] == ticker), None)
    no_trade = next((n for n in dplan["no_trade_decisions"] if n["ticker"] == ticker), None)
    if decision is None and no_trade is None:
        return None

    inference_refs = decision["inference_refs"] if decision else no_trade["reason_refs"]
    chain_inferences = []
    used_source_ids: set[str] = set()
    for inf_id in inference_refs:
        inference = inferences.get(inf_id)
        if inference is None:
            continue
        premises = [observations[obs_id] for obs_id in inference["premise_refs"] if obs_id in observations]
        for observation in premises:
            used_source_ids.update(observation["source_ref"])
        chain_inferences.append({**inference, "premises": premises})

    order = None
    if decision:
        order = next((o for o in dplan["orders"] if o["decision_ref"] == decision["decision_id"]), None)
    return {
        "action": ACTION_LABELS.get(decision["action"], decision["action"]) if decision else NO_TRADE_LABEL,
        "decision": decision,
        "order": order,
        "no_trade_reason": no_trade.get("reason") if no_trade else None,
        "inferences": chain_inferences,
        "sources": [sources[s] for s in sorted(used_source_ids, key=lambda sid: int(sid[1:])) if s in sources],
    }
