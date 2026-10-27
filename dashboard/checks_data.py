"""
「D-Plan 體檢」分頁的決策檢查：買訊號沒照做的矛盾清單、研判 vs 總經、法說會新鮮度、
訊號方向事後命中率，以及把這些結果收成分頁最上方的「今日提醒」。

不做什麼：不畫圖（dashboard/health.py）；週轉、成本、集中度、vs 0050 在 dashboard/health_data.py。
上游：每日日誌（logs/[test/]daily_log_<交易日>.json 的 Strategist、Allocator 輸出）、D-Plan。
下游：dashboard/health.py。
"""

from dataclasses import dataclass
from datetime import date as date_cls, timedelta

import pandas as pd

from strategy_replay import last_agent_output

NO_TRADE = "不動"
SIGNAL_BUY = "BUY"
SIGNAL_ORDER = ["BUY", "HOLD", "SELL"]
SIGNAL_LABELS = {"BUY": "買", "HOLD": "持有", "SELL": "賣"}
# 買訊號最後落到這幾種就算沒照做（使用者 2026-10-26 定義：訊號給買，實際是持有或賣）
BUY_NOT_FOLLOWED = (NO_TRADE, "TRIM", "SELL_ALL")
# 法說會一季一次，超過兩季沒更新就標黃（使用者 2026-10-26 定案）
EARNINGS_CALL_STALE_DAYS = 180
# 練習期 10/13–10/23 非建倉日的週轉率中位數 14.4%，約兩倍就提醒（使用者 2026-10-26 定案）
TURNOVER_ALERT_RATIO = 0.25
FORWARD_HORIZONS = (1, 5)
FORWARD_PRICE_LOOKBACK_DAYS = 10
CONFIDENCE_BUCKETS = ["低", "中", "高"]


@dataclass(frozen=True)
class Alert:
    """今日提醒的一盞燈：看到什麼、去哪一區看。"""

    message: str
    where: str


# ---------------------------------------------------------------------------
# ⑤ 買訊號沒照做
# ---------------------------------------------------------------------------


def strategist_signals(daily_log: dict | None) -> dict[str, dict]:
    """Strategist 送出的每檔訊號 {代號: {"action", "confidence"}}；沒有日誌回傳空 dict。"""

    signals = last_agent_output((daily_log or {}).get("events", []), "strategist").get("signal_analysis", {})
    return {code: {"action": s.get("action"), "confidence": s.get("confidence")} for code, s in signals.items()}


def final_actions(dplan: dict) -> dict[str, str]:
    """D-Plan 最後的動作 {代號: BUY／ADD／TRIM／SELL_ALL}；不在 decisions 裡的就是不動。"""

    return {decision["ticker"]: decision["action"] for decision in dplan.get("decisions", [])}


def signal_action_matrix(signals: dict[str, dict], finals: dict[str, str], action_labels: dict) -> pd.DataFrame:
    """交叉表：列＝Strategist 訊號，欄＝最後動作，值＝檔數。"""

    rows = [
        {"訊號": SIGNAL_LABELS.get(s["action"], s["action"]), "最後動作": action_labels.get(finals.get(code), NO_TRADE)}
        for code, s in signals.items()
    ]
    if not rows:
        return pd.DataFrame()
    matrix = pd.crosstab(pd.DataFrame(rows)["訊號"], pd.DataFrame(rows)["最後動作"])
    order = [SIGNAL_LABELS[a] for a in SIGNAL_ORDER if SIGNAL_LABELS[a] in matrix.index]
    return matrix.reindex(order)


def buy_signal_conflicts(signals: dict[str, dict], finals: dict[str, str], universe: dict, action_labels: dict) -> pd.DataFrame:
    """訊號說買、最後卻不動／減碼／出清的逐筆清單，信心高的排前面。"""

    rows = [
        {
            "代號": code,
            "名稱": universe.get(code, {}).get("name", ""),
            "信心": s["confidence"],
            "最後動作": action_labels.get(finals.get(code), NO_TRADE),
        }
        for code, s in signals.items()
        if s["action"] == SIGNAL_BUY and finals.get(code, NO_TRADE) in BUY_NOT_FOLLOWED
    ]
    table = pd.DataFrame(rows, columns=["代號", "名稱", "信心", "最後動作"])
    return table.sort_values(["信心", "代號"], ascending=[False, True]).reset_index(drop=True)


# ---------------------------------------------------------------------------
# ⑥ 研判 vs 總經、法說會新鮮度
# ---------------------------------------------------------------------------


def semiconductor_risk_off_active(daily_log: dict | None) -> bool:
    """當天 Allocator 有沒有套用半導體防禦（跟 strategy_replay.parse_daily_log 讀同一個欄位）。"""

    allocator_output = last_agent_output((daily_log or {}).get("events", []), "allocator")
    return bool(allocator_output.get("adjustment_history", {}).get("semiconductor_risk_off_applied"))


def market_view_conflicts(dplan: dict, risk_off_active: bool) -> list[str]:
    """半導體防禦啟動中，D-Plan 姿態卻是積極或淨買超。只標記，不判對錯（建倉日本來就要淨買）。"""

    if not risk_off_active:
        return []
    view = dplan.get("market_view", {})
    conflicts = []
    if view.get("stance") == "aggressive":
        conflicts.append("半導體防禦啟動中，操作姿態卻是「積極」")
    if view.get("posture", {}).get("net_exposure_intent") == "increase":
        conflicts.append("半導體防禦啟動中，委託方向卻是「淨買超」")
    return conflicts


def earnings_call_freshness(dplan: dict, universe: dict) -> pd.DataFrame:
    """D-Plan 引用的每則法說會距交易日幾天，最舊的排前面；日期取來源的 content_as_of。"""

    trade_date = date_cls.fromisoformat(dplan["trade_date"])
    sources = {source["source_id"]: source for source in dplan.get("sources", [])}
    rows = []
    for observation in dplan.get("observations", []):
        if observation.get("topic") != "earnings_call":
            continue
        source = next((sources[s] for s in observation["source_ref"] if s in sources), None)
        if source is None:
            continue
        call_date = date_cls.fromisoformat(source["content_as_of"][:10])
        code = observation["statement"].split(" ", 1)[0]
        age_days = (trade_date - call_date).days
        rows.append({"代號": code, "名稱": universe.get(code, {}).get("name", ""), "法說日期": call_date.isoformat(), "距今天數": age_days, "過舊": age_days > EARNINGS_CALL_STALE_DAYS})
    table = pd.DataFrame(rows, columns=["代號", "名稱", "法說日期", "距今天數", "過舊"])
    return table.sort_values("距今天數", ascending=False).reset_index(drop=True)


# ---------------------------------------------------------------------------
# ⑦ 訊號方向事後命中率
# ---------------------------------------------------------------------------


def collect_signal_rows(logs_by_date: dict[str, dict]) -> pd.DataFrame:
    """每天每檔一列：交易日、代號、訊號、信心。"""

    rows = [
        {"交易日": trade_date, "代號": code, "訊號": s["action"], "信心": s["confidence"]}
        for trade_date, log in logs_by_date.items()
        for code, s in strategist_signals(log).items()
        if s["action"] in SIGNAL_ORDER
    ]
    return pd.DataFrame(rows, columns=["交易日", "代號", "訊號", "信心"])


def fetch_forward_closes(codes: list[str], first_date: str, universe: dict) -> tuple[pd.DataFrame, str | None]:
    """各檔從 first_date 前幾天到今天的還原收盤價（yfinance），只拿來事後評估、不參與下單。

    Returns:
        (欄＝代號、索引＝日期的收盤價, 錯誤說明)；抓不到時回傳空表和原因。
    """

    import yfinance as yf

    if not codes:
        return pd.DataFrame(), None
    symbol_by_code = {c: f"{c}.TWO" if universe.get(c, {}).get("market_type") == "上櫃" else f"{c}.TW" for c in codes}
    start = (date_cls.fromisoformat(first_date) - timedelta(days=FORWARD_PRICE_LOOKBACK_DAYS)).isoformat()
    try:
        history = yf.download(list(symbol_by_code.values()), start=start, auto_adjust=True, progress=False)
    except Exception as error:  # noqa: BLE001 - 評估用的外部資料，失敗要顯示原因、不中斷儀表板
        return pd.DataFrame(), f"yfinance 抓收盤價失敗：{error}"
    if history.empty:
        return pd.DataFrame(), f"yfinance 沒有回傳 {start} 之後的收盤價"
    closes = history["Close"].rename(columns={symbol: code for code, symbol in symbol_by_code.items()})
    closes.index = pd.to_datetime(closes.index).tz_localize(None).normalize()
    return closes, None


def attach_forward_returns(rows: pd.DataFrame, closes: pd.DataFrame) -> pd.DataFrame:
    """補上 T+1、T+5 報酬：起點是交易日前一個收盤（D-Plan 委託用的參考價），
    T+k 是交易日當天起算第 k 個收盤。資料還不夠 k 天的留 NaN。
    """

    result = rows.copy()
    dates = list(closes.index)
    for horizon in FORWARD_HORIZONS:
        result[f"{horizon} 日後"] = [
            _forward_return(closes, dates, pd.Timestamp(trade_date), code, horizon)
            for trade_date, code in zip(result["交易日"], result["代號"])
        ]
    return result


def _forward_return(closes: pd.DataFrame, dates: list, trade_date: pd.Timestamp, code: str, horizon: int) -> float | None:
    if code not in closes.columns:
        return None
    before = [d for d in dates if d < trade_date]
    from_trade_date = [d for d in dates if d >= trade_date]
    if not before or len(from_trade_date) < horizon:
        return None
    base_close = closes.at[before[-1], code]
    later_close = closes.at[from_trade_date[horizon - 1], code]
    if pd.isna(base_close) or pd.isna(later_close) or not base_close:
        return None
    return float(later_close / base_close - 1)


def _hit_summary(groups) -> pd.DataFrame:
    first, last = f"{FORWARD_HORIZONS[0]} 日後", f"{FORWARD_HORIZONS[-1]} 日後"
    summary = groups.agg(
        筆數=(first, "count"),
        **{f"{h} 日後平均": (f"{h} 日後", "mean") for h in FORWARD_HORIZONS},
        **{f"{FORWARD_HORIZONS[-1]} 日勝率": (last, lambda r: (r.dropna() > 0).mean() if r.notna().any() else None)},
    )
    return summary


def summarize_by_signal(rows: pd.DataFrame) -> pd.DataFrame:
    """買／持有／賣三組的平均報酬與勝率。方向對的話，買 > 持有 > 賣。"""

    rated = rows.dropna(subset=[f"{FORWARD_HORIZONS[0]} 日後"])
    summary = _hit_summary(rated.groupby("訊號"))
    summary = summary.reindex([a for a in SIGNAL_ORDER if a in summary.index])
    summary.index = [SIGNAL_LABELS[a] for a in summary.index]
    return summary


def summarize_buy_confidence(rows: pd.DataFrame) -> pd.DataFrame:
    """買訊號依信心排名切三等份，看信心高的是不是真的比較準。不足 3 筆回傳空表。"""

    buys = rows[(rows["訊號"] == SIGNAL_BUY) & rows[f"{FORWARD_HORIZONS[-1]} 日後"].notna()].copy()
    if len(buys) < len(CONFIDENCE_BUCKETS):
        return pd.DataFrame()
    buys["信心分組"] = pd.qcut(buys["信心"].rank(method="first"), len(CONFIDENCE_BUCKETS), labels=CONFIDENCE_BUCKETS)
    summary = _hit_summary(buys.groupby("信心分組", observed=True))
    summary.insert(1, "平均信心", buys.groupby("信心分組", observed=True)["信心"].mean())
    return summary


# ---------------------------------------------------------------------------
# 今日提醒
# ---------------------------------------------------------------------------


def build_alerts(
    turnover: float,
    is_build_day: bool,
    hard_rule_rows: list[dict],
    conflict_count: int,
    view_conflicts: list[str],
    latest_comparison: dict | None,
) -> list[Alert]:
    """把各區的結果收成提醒；沒有任何提醒時回傳空 list。

    Args:
        turnover: 這份計畫的週轉率。
        is_build_day: 下單前沒有持股（從全現金建倉），週轉率高是正常的，不提醒。
        hard_rule_rows: health_data.hard_rule_checks() 的輸出（通過 False＝違規、None＝貼上限）。
        conflict_count: 買訊號沒照做的檔數。
        view_conflicts: market_view_conflicts() 的輸出。
        latest_comparison: {"excess", "our_drawdown", "benchmark_drawdown"}；還沒結算或抓不到 0050 傳 None。
    """

    alerts = []
    if turnover > TURNOVER_ALERT_RATIO and not is_build_day:
        alerts.append(Alert(f"換手偏高：週轉 {turnover:.1%}，提醒門檻 {TURNOVER_ALERT_RATIO:.0%}", "④ 週轉與成本"))
    for row in hard_rule_rows:
        if row["通過"] is False:
            alerts.append(Alert(f"{row['項目']}違規：{row['估算值']}", "② 下單後的部位"))
        elif row["通過"] is None:
            alerts.append(Alert(f"{row['項目']}貼上限：{row['估算值']}", "② 下單後的部位"))
    if conflict_count:
        alerts.append(Alert(f"買訊號沒照做 {conflict_count} 檔", "⑤ 訊號 vs 最後動作"))
    alerts.extend(Alert(text, "⑥ 研判 vs 總經") for text in view_conflicts)
    alerts.extend(_performance_alerts(latest_comparison))
    return alerts


def _performance_alerts(latest: dict | None) -> list[Alert]:
    if not latest:
        return []
    alerts = []
    if latest.get("excess") is not None and not pd.isna(latest["excess"]) and latest["excess"] < 0:
        alerts.append(Alert(f"落後 0050：超額報酬 {latest['excess']:+.2%}", "③ 淨值 vs 0050"))
    ours, benchmark = latest.get("our_drawdown"), latest.get("benchmark_drawdown")
    if ours is not None and benchmark is not None and not pd.isna(benchmark) and ours > benchmark:
        alerts.append(Alert(f"回撤比 0050 大：{ours:.2%} vs {benchmark:.2%}", "③ 淨值 vs 0050"))
    return alerts
