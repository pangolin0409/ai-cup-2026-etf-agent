"""
策略回放：改了規則之後，用新規則把練習期過去 N 天重跑一次，比對改前改後的買賣（#19）

做法（/strategy-replay skill 會依序呼叫）：
    python3 strategy_replay.py run --code-root <main 的 worktree> --days N --output before.json
    python3 strategy_replay.py run --code-root .                   --days N --output after.json
    python3 strategy_replay.py compare before.json after.json

--code-root 決定「用哪一版程式做決策」；資料（日誌、持股快照、選股名單）一律讀這支
腳本所在的 repo——main 的 worktree 沒有 data/、logs/ 這些不進版控的檔案。

回放規則（CLAUDE.md「策略改動的回放驗證」）：
- 指標用 logs/test/daily_log_<T>.json 當天實際跑出來的 market_data，不重抓 yfinance。
- 起點用 data/test/portfolio_history/ 裡「第一個回放日前一天」的真實持股，不從空手開始。
- T 日決策只用 T 日日誌；成交價才看 T 收盤後的資料（下一份日誌的前日收盤價）。
- Strategist／Meta 一律用規則版（StubGeminiClient 同款），結果固定、可重現。
  正式流程每天都用 LLM，所以這裡量的是「規則改動本身」的效果，不是正式行為的完整重現。
- 不呼叫任何寫檔函數；會寫入的 settings 路徑另外導到暫存資料夾當保險。

成交價：10/08 以前的日誌是舊的「一次跑完」設計，market_data 本身就有 T 日成交均價；
10/12 起只寫 D-Plan，日誌裡只有 T-1 收盤價，T 日改用下一份日誌的 order_sizing_close
（＝T 收盤價）代替均價。改前改後用同一套價格，差異只來自規則。
"""

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

DATA_ROOT = Path(__file__).resolve().parent
DEFAULT_DATA_SET = "test"  # 練習期重置後，舊一輪資料封存成 test_archive_MMDD，用 --data-set 指定


def practice_dirs(data_set: str) -> dict[str, Path]:
    """一輪練習期的日誌、持股快照、記憶庫（ADR-0012 每日落定版本）資料夾。"""

    return {
        "logs": DATA_ROOT / "logs" / data_set,
        "portfolio_history": DATA_ROOT / "data" / data_set / "portfolio_history",
        "memory_history": DATA_ROOT / "data" / data_set / "memory_history",
    }


DAILY_LOG_PREFIX = "daily_log_"
PORTFOLIO_SNAPSHOT_PREFIX = "portfolio_"

# 「賣了又買回」的判斷窗口：同一檔股票賣出後幾個交易日內又買進，算一次來回交易
ROUND_TRIP_WINDOW_TRADING_DAYS = 5

REPLAY_HASH_SEED = "0"  # 見 _ensure_fixed_hash_seed()

BUY, SELL, HOLD = "BUY", "SELL", "HOLD"
TSMC_CODE = "2330"  # #27 指標：2330 最大權重（單股上限 25%）
COMPLIANCE_PASS_STATUSES = {"PASS"}

# 屬於「程式」而不是「資料」的 settings 路徑，跟著 --code-root 走
CODE_SETTING_NAMES = {"PROJECT_ROOT", "PROMPTS_DIR"}

# 會被寫入的 settings 路徑：回放不呼叫寫檔函數，這裡再整組導到暫存資料夾當保險
WRITABLE_SETTING_NAMES = [
    "CURRENT_PORTFOLIO_PATH",
    "PORTFOLIO_HISTORY_DIR",
    "DATAPACKS_DIR",
    "PLAN_RECORDS_DIR",
    "LOGS_DIR",
    "EVENTS_DIR",
    "REPORTS_DIR",
    "SINGLE_STOCK_OVERAGE_TRACKER_PATH",
    "REENTRY_COOLDOWN_TRACKER_PATH",
    "WARNING_LOG_PATH",
    "ACTIVE_SHARE_STREAK_PATH",
    "MACRO_RISK_OFF_STATE_PATH",  # 以上四個是記憶庫之前的舊路徑，回放 main 舊版程式時仍要導走
    "MEMORY_STORE_PATH",
    "MEMORY_HISTORY_DIR",
]


# ---------------------------------------------------------------------------
# 讀練習期資料（純函數，不碰專案模組）
# ---------------------------------------------------------------------------


def _date_from_filename(path: Path, prefix: str) -> str:
    return path.stem[len(prefix):]


def last_agent_output(events: list[dict], agent_name: str) -> dict:
    """日誌裡某個節點最後一次的輸出；Allocator 被退件重跑時，最後一次才是送出的版本。

    放這裡、不放 utils/：本檔頂層只能 import 標準庫，專案模組要等 --code-root 決定版本才載入。
    """

    outputs = [e["output_summary"] for e in events if e.get("agent") == agent_name]
    return outputs[-1] if outputs else {}


def parse_daily_log(log: dict) -> dict:
    """從一份日誌取出回放需要的當天輸入：market_data、market_condition、半導體 risk-off 是否啟動。

    risk-off 狀態沒有單獨記錄，從 Allocator 輸出的 semiconductor_risk_off_applied 還原
    （Allocator 就是照 state["semiconductor_risk_off"]["active"] 填這個欄位）。
    """

    events = log["events"]
    market_output = last_agent_output(events, "load_market_data")
    allocator_output = last_agent_output(events, "allocator")
    risk_off_active = allocator_output.get("adjustment_history", {}).get("semiconductor_risk_off_applied", False)
    return {
        "market_data": market_output["market_data"],
        "market_condition": market_output["market_condition"],
        "semiconductor_risk_off_active": bool(risk_off_active),
    }


def load_daily_inputs(logs_dir: Path) -> dict[str, dict]:
    """{日期: parse_daily_log() 的結果}，日期由舊到新。"""

    daily_inputs = {}
    for path in sorted(logs_dir.glob(f"{DAILY_LOG_PREFIX}*.json")):
        log = json.loads(path.read_text(encoding="utf-8"))
        daily_inputs[_date_from_filename(path, DAILY_LOG_PREFIX)] = parse_daily_log(log)
    return daily_inputs


HISTORY_INDICATOR_FIELDS = ("MA20", "MA60", "K", "D", "bb_pct_b")
INDICATOR_HISTORY_DAYS = 10  # 跟 settings.SIGNAL_HISTORY_DAYS 對齊；這支腳本不載入專案設定，所以另外寫


def attach_indicator_history(daily_inputs: dict[str, dict], history_days: int = INDICATOR_HISTORY_DAYS) -> None:
    """把前幾份日誌的指標掛到當天 market_data[代號]["indicator_history"]（由舊到新，不含當天）。

    信號平滑（#6）要知道前幾天的條件；舊日誌沒有存歷史，從相鄰日誌補。只用 T 日以前的日誌，
    不會偷看未來。日誌缺天（例如 9/25–9/26）就當成相鄰，跟正式流程用交易日序列一樣。
    """

    dates = list(daily_inputs)
    for index, day in enumerate(dates):
        previous_days = dates[max(index - history_days, 0):index]
        for code, indicators in daily_inputs[day]["market_data"].items():
            if "indicator_history" in indicators:
                continue  # 新日誌已經存了從 K 線算的真實歷史，比相鄰日誌補的準（不會漏掉缺天）
            indicators["indicator_history"] = [
                {field: daily_inputs[previous]["market_data"][code][field] for field in HISTORY_INDICATOR_FIELDS}
                for previous in previous_days
                if code in daily_inputs[previous]["market_data"]
            ]


def load_portfolio_snapshots(history_dir: Path) -> dict[str, dict]:
    """{結算日: 當天收盤後的真實持股快照}。"""

    return {
        _date_from_filename(path, PORTFOLIO_SNAPSHOT_PREFIX): json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(history_dir.glob(f"{PORTFOLIO_SNAPSHOT_PREFIX}*.json"))
    }


def list_replayable_days(log_dates: list[str], snapshot_dates: list[str]) -> list[str]:
    """能回放的日子：前一份日誌那天有持股快照（起點），而且後面還有一份日誌（成交價）。"""

    replayable = []
    for index in range(1, len(log_dates) - 1):
        previous_log_date = log_dates[index - 1]
        if previous_log_date in snapshot_dates:
            replayable.append(log_dates[index])
    return replayable


def choose_replay_days(replayable_days: list[str], requested_days: int | None) -> tuple[list[str], str | None]:
    """取最近 N 天，回傳 (回放日, 提醒訊息)。N 超過可用天數就用全部天數並提醒。"""

    if requested_days is None or requested_days >= len(replayable_days):
        warning = None
        if requested_days is not None and requested_days > len(replayable_days):
            warning = f"要求 {requested_days} 天，只有 {len(replayable_days)} 天可回放，改用全部天數"
        return list(replayable_days), warning
    return replayable_days[-requested_days:], None


def is_plan_only_log(market_data: dict) -> bool:
    """10/12 起只寫 D-Plan 的日誌有 order_sizing_date；舊的「一次跑完」日誌沒有。"""

    first_indicators = next(iter(market_data.values()), {})
    return "order_sizing_date" in first_indicators


def build_settlement_prices(today_market_data: dict, next_market_data: dict) -> dict[str, dict]:
    """T 日結算價 {代號: {"average_price", "close"}}。

    - 收盤價：下一份日誌的 order_sizing_close（＝T 收盤價）；查不到才退回 T 日誌自己的 close。
    - 成交均價：舊日誌有 T 日均價就用；只寫 D-Plan 的日誌沒有，用 T 收盤價代替。
    """

    plan_only = is_plan_only_log(today_market_data)
    settlement_prices = {}
    for code, indicators in today_market_data.items():
        next_day_indicators = next_market_data.get(code, {})
        close_price = next_day_indicators.get("order_sizing_close", indicators.get("close"))
        average_price = close_price if plan_only else indicators.get("average_price", close_price)
        settlement_prices[code] = {"average_price": average_price, "close": close_price}
    return settlement_prices


def holdings_shares(holdings: dict) -> dict[str, int]:
    return {code: position.get("shares", 0) for code, position in holdings.items()}


def extract_trades(shares_before: dict[str, int], shares_after: dict[str, int]) -> list[dict]:
    """比對結算前後股數，列出實際成交的買賣。"""

    trades = []
    for code in sorted(set(shares_before) | set(shares_after)):
        shares_change = shares_after.get(code, 0) - shares_before.get(code, 0)
        if shares_change == 0:
            continue
        trades.append({"code": code, "action": BUY if shares_change > 0 else SELL, "shares": abs(shares_change)})
    return trades


# ---------------------------------------------------------------------------
# 統計（純函數）
# ---------------------------------------------------------------------------


def count_round_trips(daily_records: list[dict], window_trading_days: int = ROUND_TRIP_WINDOW_TRADING_DAYS) -> int:
    """賣出後 window 個交易日內又買回同一檔，算一次來回交易。"""

    last_sell_day_index: dict[str, int] = {}
    round_trips = 0
    for day_index, record in enumerate(daily_records):
        for trade in record["trades"]:
            code = trade["code"]
            if trade["action"] == SELL:
                last_sell_day_index[code] = day_index
            elif code in last_sell_day_index and day_index - last_sell_day_index[code] <= window_trading_days:
                round_trips += 1
                del last_sell_day_index[code]
    return round_trips


def count_buy_hold_flips(daily_records: list[dict]) -> int:
    """同一檔股票相鄰兩天信號 BUY↔HOLD 互換的次數（#6 信號平滑要降的就是這個）。"""

    flips = 0
    for previous_record, record in zip(daily_records, daily_records[1:]):
        previous_actions = previous_record.get("signal_actions", {})
        for code, action in record.get("signal_actions", {}).items():
            if {previous_actions.get(code), action} == {BUY, HOLD}:
                flips += 1
    return flips


def summarize_replay(replay_result: dict) -> dict:
    daily_records = replay_result["daily"]
    all_trades = [trade for record in daily_records for trade in record["trades"]]
    return {
        "trade_count": len(all_trades),
        "buy_count": sum(1 for trade in all_trades if trade["action"] == BUY),
        "sell_count": sum(1 for trade in all_trades if trade["action"] == SELL),
        "round_trip_count": count_round_trips(daily_records),
        "transaction_cost": sum(record["transaction_cost"] for record in daily_records),
        "compliance_fail_days": sum(
            1 for record in daily_records if record["compliance_status"] not in COMPLIANCE_PASS_STATUSES
        ),
        "final_account_value": daily_records[-1]["account_value"] if daily_records else replay_result["start"]["account_value"],
        "buy_hold_flip_count": count_buy_hold_flips(daily_records),
        "hold_signal_buy_count": sum(len(record.get("hold_signal_buy_codes", [])) for record in daily_records),
        "max_cash_ratio": max((record.get("cash_ratio", 0.0) for record in daily_records), default=0.0),
        "min_cash_ratio": min((record.get("cash_ratio", 0.0) for record in daily_records), default=0.0),
        "max_tsmc_weight": max((record.get("tsmc_weight", 0.0) for record in daily_records), default=0.0),
        "relaxation_days": sum(1 for record in daily_records if record.get("relaxations")),
    }


def _trade_directions(daily_records: list[dict]) -> set[tuple[str, str, str]]:
    return {(record["date"], trade["code"], trade["action"]) for record in daily_records for trade in record["trades"]}


def actual_daily_trades(replay_days: list[str], start_date: str, snapshots: dict[str, dict]) -> list[dict]:
    """練習期實際發生的買賣：相鄰兩天真實持股快照的股數差。"""

    daily_records = []
    previous_date = start_date
    for day in replay_days:
        if day not in snapshots or previous_date not in snapshots:
            previous_date = day
            continue
        trades = extract_trades(
            holdings_shares(snapshots[previous_date]["holdings"]), holdings_shares(snapshots[day]["holdings"])
        )
        daily_records.append({"date": day, "trades": trades})
        previous_date = day
    return daily_records


def compute_agreement_rate(replay_records: list[dict], actual_records: list[dict]) -> float | None:
    """規則版回放 vs 實際交易的吻合率 = 兩邊同一天、同一檔、同方向的交易數 ÷ 任一邊有的交易數。"""

    replay_trades = _trade_directions(replay_records)
    actual_trades = _trade_directions(actual_records)
    union = replay_trades | actual_trades
    if not union:
        return None
    return len(replay_trades & actual_trades) / len(union)


# ---------------------------------------------------------------------------
# 輸出表格（純函數）
# ---------------------------------------------------------------------------

COMPARISON_ROWS = [
    ("trade_count", "交易筆數", "{:,.0f}"),
    ("buy_count", "　其中買進", "{:,.0f}"),
    ("sell_count", "　其中賣出", "{:,.0f}"),
    ("round_trip_count", f"來回交易（{ROUND_TRIP_WINDOW_TRADING_DAYS} 日內賣了又買）", "{:,.0f}"),
    ("transaction_cost", "交易成本（元）", "{:,.0f}"),
    ("compliance_fail_days", "合規沒過的天數", "{:,.0f}"),
    ("final_account_value", "期末淨值（元）", "{:,.0f}"),
    ("buy_hold_flip_count", "BUY↔HOLD 信號翻轉", "{:,.0f}"),
    ("hold_signal_buy_count", "HOLD 信號卻買進", "{:,.0f}"),
    ("max_cash_ratio", "現金比例最高", "{:.1%}"),
    ("min_cash_ratio", "現金比例最低", "{:.1%}"),
    ("max_tsmc_weight", "2330 最大權重", "{:.1%}"),
    ("relaxation_days", "限制帳觸發讓步的天數", "{:,.0f}"),
]


def _format_difference(value_after: float, value_before: float, number_format: str) -> str:
    difference = value_after - value_before
    if difference == 0:
        return "0"
    sign = "+" if difference > 0 else "−"
    return sign + number_format.format(abs(difference))


def render_comparison_table(before_summary: dict, after_summary: dict) -> str:
    lines = ["| 指標 | 改前 | 改後 | 差異 |", "|---|---|---|---|"]
    for key, label, number_format in COMPARISON_ROWS:
        value_before, value_after = before_summary[key], after_summary[key]
        lines.append(
            f"| {label} | {number_format.format(value_before)} | {number_format.format(value_after)} | "
            f"{_format_difference(value_after, value_before, number_format)} |"
        )
    return "\n".join(lines)


def render_multi_comparison_table(labeled_results: list[tuple[str, dict]]) -> str:
    """多組回放並排比較（#6 四組實驗）：第一組當基準，其餘欄位附上跟基準的差異。"""

    labels = [label for label, _ in labeled_results]
    summaries = [summarize_replay(result) for _, result in labeled_results]
    lines = ["| 指標 | " + " | ".join(labels) + " |", "|---|" + "---|" * len(labels)]
    for key, label, number_format in COMPARISON_ROWS:
        baseline_value = summaries[0][key]
        cells = [number_format.format(baseline_value)]
        for summary in summaries[1:]:
            difference = _format_difference(summary[key], baseline_value, number_format)
            cells.append(f"{number_format.format(summary[key])}（{difference}）")
        lines.append(f"| {label} | " + " | ".join(cells) + " |")
    return "\n".join(lines)


def _format_trades(trades: list[dict]) -> str:
    if not trades:
        return "—"
    return "、".join(f"{'買' if trade['action'] == BUY else '賣'} {trade['code']}" for trade in trades)


def render_daily_differences(before_records: list[dict], after_records: list[dict]) -> str:
    """只列改前改後交易不同的日子。"""

    lines = ["| 日期 | 改前 | 改後 |", "|---|---|---|"]
    for before_record, after_record in zip(before_records, after_records):
        if _trade_directions([before_record]) == _trade_directions([after_record]):
            continue
        lines.append(
            f"| {before_record['date']} | {_format_trades(before_record['trades'])} | "
            f"{_format_trades(after_record['trades'])} |"
        )
    if len(lines) == 2:
        return "（每天的交易都一樣）"
    return "\n".join(lines)


def render_report(before: dict, after: dict, agreement_rate: float | None) -> str:
    replay_days = [record["date"] for record in before["daily"]]
    period = f"{replay_days[0]}–{replay_days[-1]}，{len(replay_days)} 天" if replay_days else "0 天"
    agreement_text = "無法計算" if agreement_rate is None else f"{agreement_rate:.0%}"
    sections = [
        f"回放期間：{period}（起點：{before['start']['date']} 真實持股）",
        "",
        render_comparison_table(summarize_replay(before), summarize_replay(after)),
        "",
        f"規則版改前 vs 實際交易吻合率：**{agreement_text}**（太低代表回放跟正式的 LLM 決策差很多，參考價值有限）",
        "",
        "<details><summary>逐日差異</summary>",
        "",
        render_daily_differences(before["daily"], after["daily"]),
        "",
        "</details>",
    ]
    return "\n".join(sections)


# ---------------------------------------------------------------------------
# 執行回放（要載入 --code-root 那一版的專案模組）
# ---------------------------------------------------------------------------


class RuleOnlyGeminiClient:
    """跟 test/conftest.py 的 StubGeminiClient 同款：永遠走規則版 fallback，不呼叫 Gemini。"""

    def __init__(self, *args, **kwargs):
        """Agent 依任務分級傳 model=（#15），替身照收不用。"""

    def call_with_guardrail(self, prompt, schema_validator, fallback_fn):
        return fallback_fn(), "fallback_no_llm"


def _import_project(code_root: Path) -> dict:
    """把 code_root 放到 sys.path 最前面，再載入決策需要的模組——決定「用哪一版程式」。"""

    os.environ["TEST_MODE"] = "true"  # 回放對象是測試帳戶，路徑、開賽日要跟 --mode test 一致
    sys.path.insert(0, str(code_root))

    from config import settings
    import agents.meta_agent as meta_agent_module
    import agents.strategist as strategist_module
    import orchestrator
    try:
        from agents.allocator.orders import calculate_transaction_fee
    except ModuleNotFoundError:  # code_root 是 Allocator 拆成套件（#32）之前的版本
        from agents.allocator import calculate_transaction_fee
    try:
        from utils.data.market_data import MarketDataLoader
        from utils.settle.portfolio_writer import settle_positions
        from utils.runtime.state_manager import create_initial_state
    except ModuleNotFoundError:  # code_root 是 utils/ 分子資料夾（#32）之前的版本
        from utils.market_data import MarketDataLoader
        from utils.portfolio_writer import settle_positions
        from utils.state_manager import create_initial_state

    loaded_from = Path(orchestrator.__file__).resolve().parent
    if loaded_from != code_root:
        raise RuntimeError(f"載入的程式來自 {loaded_from}，不是指定的 {code_root}")

    return {
        "settings": settings,
        "meta_agent_module": meta_agent_module,
        "strategist_module": strategist_module,
        "orchestrator": orchestrator,
        "calculate_transaction_fee": calculate_transaction_fee,
        "MarketDataLoader": MarketDataLoader,
        "settle_positions": settle_positions,
        "create_initial_state": create_initial_state,
    }


def _redirect_settings_paths(settings, code_root: Path, data_root: Path, sandbox_dir: Path) -> None:
    """資料路徑一律改讀 data_root；寫入路徑導到暫存。

    資料一律讀同一份，改前改後才不會因為資料不同而有差異——例如
    data/active_etf_holdings.json 有進版控，main 的版本可能比工作目錄舊。
    """

    for name in dir(settings):
        value = getattr(settings, name)
        if not name.isupper() or not isinstance(value, Path) or name in CODE_SETTING_NAMES:
            continue
        try:
            relative_path = value.resolve().relative_to(code_root)
        except ValueError:
            continue
        data_root_path = data_root / relative_path
        if data_root_path.exists():
            setattr(settings, name, data_root_path)

    for name in WRITABLE_SETTING_NAMES:
        if hasattr(settings, name):
            setattr(settings, name, sandbox_dir / getattr(settings, name).name)


def _build_rule_only_graph(project: dict, daily_input_holder: dict):
    """正式的 LangGraph 流程，只換掉兩處：市場資料改讀當天日誌、LLM 改走規則版。"""

    def load_logged_market_data(state: dict) -> dict:
        return {
            "market_data": daily_input_holder["market_data"],
            "market_condition": daily_input_holder["market_condition"],
            "errors": list(state.get("errors", [])),
        }

    project["orchestrator"].load_market_data_node = load_logged_market_data
    project["strategist_module"].GeminiClient = RuleOnlyGeminiClient
    project["meta_agent_module"].GeminiClient = RuleOnlyGeminiClient
    return project["orchestrator"].build_orchestrator()


def _transaction_cost(project: dict, trades: list[dict], settlement_prices: dict) -> float:
    fee_function = project["calculate_transaction_fee"]
    return sum(
        fee_function(trade["action"], trade["shares"] * settlement_prices[trade["code"]]["average_price"])
        for trade in trades
    )


def load_memory_snapshot(memory_history_dir: Path, date: str) -> dict | None:
    """起點那天落定的記憶庫；記憶庫上線（ADR-0012）之前的日子沒有，回傳 None。"""

    path = memory_history_dir / f"memory_{date}.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else None


def build_start_portfolio(start_snapshot: dict, memory: dict | None, competition_start: str) -> dict:
    """回放起點：持股快照＋當天真實的記憶。

    記憶庫上線前沒有記憶：倉位標籤用快照裡的，寬限期與冷卻期追蹤沒有歷史紀錄，起點空白。
    單股超限照正式流程丟掉開賽前的紀錄（utils/settle/memory_store.py memory_to_pipeline_inputs()）。
    回放只接倉位標籤、冷卻期、單股超限；Active Share 連續天數、risk-off 回放各自處理。
    """

    stocks = (memory or {}).get("stocks", {})
    holdings = {
        code: {
            **holding,
            **{key: stocks[code][key] for key in ("position_tag", "breakout_seen") if key in stocks.get(code, {})},
        }
        for code, holding in start_snapshot["holdings"].items()
    }
    return {
        "holdings": holdings,
        "cash": start_snapshot["cash"],
        "account_value": start_snapshot["account_value"],
        "overage_tracker": {
            code: {"over_since": entry["over_limit_since"]}
            for code, entry in stocks.items()
            if entry.get("over_limit_since") and entry["over_limit_since"] >= competition_start
        },
        "reentry_cooldown_tracker": {code: entry["sold_out_on"] for code, entry in stocks.items() if entry.get("sold_out_on")},
    }


def build_empty_start_portfolio(start_snapshot: dict) -> dict:
    """空手起點（--start-empty）：同一天的淨值全部是現金，沒有持股與跨天記憶。

    只用來驗「空手起跑連跑 N 天現金都守得住」這類不變量（ADR-0013 L5）；
    比較改前改後仍用真實持股起點，空手測不到停損、超買等賣出訊號。
    """

    return {
        "holdings": {},
        "cash": start_snapshot["account_value"],
        "account_value": start_snapshot["account_value"],
        "overage_tracker": {},
        "reentry_cooldown_tracker": {},
    }


def summarize_ledger(final_state: dict) -> dict:
    """當天限制帳的讓步與守不住的規則（ADR-0013）；限制帳上線前的程式沒有這些欄位，回傳空的。"""

    return {
        "relaxations": [
            {"code": limit["code"], "for_rule": limit["for_rule"]}
            for limit in final_state.get("trade_limits", []) if limit.get("kind") == "relax"
        ],
        "unresolved_rules": final_state.get("adjustment_history", {}).get("unresolved_rules", []),
    }


def _replay_one_day(project: dict, graph, daily_input_holder: dict, portfolio: dict, day: str, day_input: dict,
                    next_day_input: dict, static_inputs: dict) -> tuple[dict, dict]:
    """跑一天：決策（正式流程）→ 結算（正式的 settle_positions），回傳 (新持股, 當天紀錄)。"""

    daily_input_holder.update(day_input)
    initial_state = project["create_initial_state"](
        date=day,
        account_value=portfolio["account_value"],
        current_cash=portfolio["cash"],
        current_holdings=portfolio["holdings"],
        candidate_pool=static_inputs["candidate_pool"],
        historical_return=static_inputs["historical_return"],
        active_etf_holdings=static_inputs["active_etf_holdings"],
        overage_tracker=portfolio["overage_tracker"],
        semiconductor_risk_off={"active": day_input["semiconductor_risk_off_active"], "raw_triggered": False,
                                "sox_cumulative_return_pct": None},
        plan_only=is_plan_only_log(day_input["market_data"]),
    )
    if "reentry_cooldown_tracker" in initial_state:  # 冷卻期追蹤（#25），舊版程式沒有這個欄位
        initial_state["reentry_cooldown_tracker"] = portfolio["reentry_cooldown_tracker"]
    final_state = graph.invoke(initial_state)

    settlement_prices = build_settlement_prices(day_input["market_data"], next_day_input["market_data"])
    new_holdings, new_cash, new_account_value, unfilled_codes = project["settle_positions"](
        portfolio["holdings"],
        portfolio["cash"],
        final_state["allocation_plan"],
        final_state["final_decision"]["final_decision"]["status"],
        final_state.get("signal_analysis", {}),
        settlement_prices,
    )
    trades = extract_trades(holdings_shares(portfolio["holdings"]), holdings_shares(new_holdings))
    signal_analysis = final_state.get("signal_analysis", {})
    new_portfolio = {
        "holdings": new_holdings,
        "cash": new_cash,
        "account_value": new_account_value,
        "overage_tracker": final_state.get("overage_tracker", portfolio["overage_tracker"]),
        "reentry_cooldown_tracker": final_state.get("reentry_cooldown_tracker", portfolio["reentry_cooldown_tracker"]),
    }
    record = {
        "date": day,
        "trades": trades,
        "transaction_cost": _transaction_cost(project, trades, settlement_prices),
        "unfilled_codes": unfilled_codes,
        "compliance_status": final_state.get("compliance_check", {}).get("compliance_status", "UNKNOWN"),
        "final_decision": final_state["final_decision"]["final_decision"]["status"],
        "account_value": new_account_value,
        "cash_ratio": new_cash / new_account_value if new_account_value else 0.0,
        "tsmc_weight": _holding_weight(TSMC_CODE, new_holdings, settlement_prices, new_account_value),
        "signal_actions": {code: signal.get("action") for code, signal in signal_analysis.items()},
        "sell_types": {code: signal["sell_type"] for code, signal in signal_analysis.items() if signal.get("sell_type")},
        "hold_signal_buy_codes": [
            trade["code"] for trade in trades
            if trade["action"] == BUY and signal_analysis.get(trade["code"], {}).get("action") == HOLD
        ],
        **summarize_ledger(final_state),
    }
    return new_portfolio, record


def _holding_weight(code: str, holdings: dict, settlement_prices: dict, account_value: float) -> float:
    """收盤後某檔持股占淨值：股數 × T 收盤價 ÷ 淨值。"""

    shares = holdings.get(code, {}).get("shares", 0)
    close_price = settlement_prices.get(code, {}).get("close") or 0.0
    return shares * close_price / account_value if account_value else 0.0


def _apply_setting_overrides(settings, overrides: list[str]) -> dict[str, str]:
    """--setting NAME=VALUE：同一版程式切換實驗組（#6）。只接受 settings 已有的名稱，打錯直接報錯；值照原本型別轉換。"""

    applied = {}
    for override in overrides:
        name, _, value = override.partition("=")
        if not hasattr(settings, name):
            raise ValueError(f"settings 沒有 {name}，無法覆寫")
        current_value = getattr(settings, name)
        if isinstance(current_value, bool):
            typed_value = value.lower() in ("true", "1")
        elif isinstance(current_value, (int, float)):
            typed_value = type(current_value)(value)  # 照原本型別轉換，數字門檻才不會變成字串
        else:
            typed_value = value
        setattr(settings, name, typed_value)
        applied[name] = value
    return applied


def disable_risk_off(daily_inputs: dict[str, dict]) -> None:
    """把每天的半導體防禦改成沒開，量「防禦整組不存在」的效果（#35）。

    回放的防禦狀態照抄日誌、不重算觸發，改 SOX 門檻關不掉，只能在這裡蓋掉。
    """

    for day_input in daily_inputs.values():
        day_input["semiconductor_risk_off_active"] = False


def run_replay(
    code_root: Path, requested_days: int | None, setting_overrides: list[str] | None = None, start_empty: bool = False,
    data_set: str = DEFAULT_DATA_SET, risk_off_disabled: bool = False,
) -> dict:
    project = _import_project(code_root)
    applied_overrides = _apply_setting_overrides(project["settings"], setting_overrides or [])
    sandbox_dir = Path(tempfile.mkdtemp(prefix="strategy_replay_"))
    _redirect_settings_paths(project["settings"], code_root, DATA_ROOT, sandbox_dir)

    dirs = practice_dirs(data_set)
    daily_inputs = load_daily_inputs(dirs["logs"])
    if risk_off_disabled:
        disable_risk_off(daily_inputs)
    attach_indicator_history(daily_inputs)
    snapshots = load_portfolio_snapshots(dirs["portfolio_history"])
    log_dates = list(daily_inputs)
    replay_days, warning = choose_replay_days(list_replayable_days(log_dates, list(snapshots)), requested_days)
    if not replay_days:
        raise RuntimeError("沒有可回放的日子（需要前一天的持股快照與下一份日誌）")

    start_date = log_dates[log_dates.index(replay_days[0]) - 1]
    start_snapshot = snapshots[start_date]
    portfolio = build_empty_start_portfolio(start_snapshot) if start_empty else build_start_portfolio(
        start_snapshot, load_memory_snapshot(dirs["memory_history"], start_date), project["settings"].COMPETITION_START
    )

    loader = project["MarketDataLoader"]()
    static_inputs = {
        "candidate_pool": loader.load_candidate_pool(),
        "historical_return": loader.load_historical_return(),
        "active_etf_holdings": loader.load_active_etf_holdings(),
    }
    daily_input_holder: dict = {}
    graph = _build_rule_only_graph(project, daily_input_holder)

    daily_records = []
    for day in replay_days:
        next_day = log_dates[log_dates.index(day) + 1]
        portfolio, record = _replay_one_day(
            project, graph, daily_input_holder, portfolio, day, daily_inputs[day], daily_inputs[next_day], static_inputs
        )
        daily_records.append(record)

    return {
        "code_root": str(code_root),
        "setting_overrides": applied_overrides,
        "data_set": data_set,
        "risk_off_disabled": risk_off_disabled,
        "warning": warning,
        "start": {"date": start_date, "account_value": start_snapshot["account_value"], "empty": start_empty},
        "daily": daily_records,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="策略回放：比對改前改後過去 N 天的買賣")
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="用指定版本的程式回放，結果寫成 JSON")
    run_parser.add_argument("--code-root", required=True, help="要用哪一版程式做決策（repo 或 worktree 路徑）")
    run_parser.add_argument("--days", type=int, default=None, help="回放最近幾天（預設全部可用天數）")
    run_parser.add_argument("--output", required=True, help="結果 JSON 路徑")
    run_parser.add_argument(
        "--setting", action="append", default=[], help="覆寫 settings 值，例如 NO_TRADE_BAND_PCT=0.01（可重複）"
    )
    run_parser.add_argument(
        "--start-empty", action="store_true", help="空手起跑（驗不變量用，例：ADR-0013 L5）；比較改前改後不要用"
    )

    run_parser.add_argument(
        "--data-set", default=DEFAULT_DATA_SET, help="哪一輪練習期資料，例如 test_archive_1020（讀 logs/ 與 data/ 底下同名資料夾）"
    )
    run_parser.add_argument(
        "--risk-off-disabled", action="store_true", help="每天都當作半導體防禦沒開（日誌記的開關會被蓋掉）"
    )

    compare_parser = subparsers.add_parser("compare", help="比對兩次回放，印出改前改後表格")
    compare_parser.add_argument("before", help="改前（main）的回放結果 JSON")
    compare_parser.add_argument("after", help="改後（工作目錄）的回放結果 JSON")

    compare_many_parser = subparsers.add_parser("compare-many", help="多組回放並排比較，第一組當基準")
    compare_many_parser.add_argument("results", nargs="+", help="標籤=回放結果JSON，例如 ①現況=before.json")
    return parser.parse_args()


def _ensure_fixed_hash_seed() -> None:
    """固定 Python 字串雜湊種子後重新啟動自己。

    正式流程有些決策會受 set 的走訪順序影響（同一份程式、同一天資料，換個種子
    9/29 就會多買一檔 1802），種子不固定的話，改前改後的差異會混進這種隨機差異。
    """

    if os.environ.get("PYTHONHASHSEED") != REPLAY_HASH_SEED:
        os.environ["PYTHONHASHSEED"] = REPLAY_HASH_SEED
        os.execv(sys.executable, [sys.executable, *sys.argv])


def main() -> int:
    _ensure_fixed_hash_seed()
    args = parse_args()
    if args.command == "run":
        result = run_replay(
            Path(args.code_root).resolve(), args.days, args.setting, args.start_empty,
            args.data_set, args.risk_off_disabled,
        )
        Path(args.output).write_text(json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8")
        if result["warning"]:
            print(f"⚠️ {result['warning']}")
        print(f"回放完成：{len(result['daily'])} 天 → {args.output}")
        return 0

    if args.command == "compare-many":
        labeled_results = []
        for item in args.results:
            label, _, path = item.partition("=")
            labeled_results.append((label, json.loads(Path(path).read_text(encoding="utf-8"))))
        print(render_multi_comparison_table(labeled_results))
        return 0

    before = json.loads(Path(args.before).read_text(encoding="utf-8"))
    after = json.loads(Path(args.after).read_text(encoding="utf-8"))
    replay_days = [record["date"] for record in before["daily"]]
    actual_records = actual_daily_trades(
        replay_days, before["start"]["date"],
        load_portfolio_snapshots(practice_dirs(before.get("data_set", DEFAULT_DATA_SET))["portfolio_history"]),
    )
    print(render_report(before, after, compute_agreement_rate(before["daily"], actual_records)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
