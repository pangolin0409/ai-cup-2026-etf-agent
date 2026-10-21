"""資料包（DataPack）：主辦方每天提供的前日結算結果（見 official_doc/DataPack_規格書_v4.3.md）

D-Plan v4.3 起，委託公式的分母是資料包的 account.nav_tradable、賣出上限是資料包的
holdings[].shares——股數、現金、淨值一律以資料包為準，不再只靠自己模擬。

兩個來源走同一套匯入流程（settle.py）：
- 正式模式：主辦方的資料包（後台「文件繳交」頁下載）。
- 練習模式：沒有主辦方資料包，自己模擬結算後照規格產生一份（build_mock_datapack），
  標註 _NOTE 註明是練習模擬。每天練習就等於在演練正式的匯入流程。

資料包不提供成本價、持有天數、倉位標籤（Strategist 判斷停損／超買減碼要用），這三樣
沿用自己依實際成交算出來的紀錄（merge_into_portfolio）。

存放：跟 D-Plan、報告書放同一個作業日資料夾 reports/{作業日}/（utils/runtime/report_paths.py）；
主辦方下載的檔案放進去就算存檔，內容相同不再另寫一份。10/21 前的存檔在 settings.DATAPACKS_DIR，只讀。
"""

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import settings
from utils.runtime.report_paths import reports_dir_for_plan
from utils.runtime.trading_calendar import previous_trading_day

DATAPACK_DOC_TYPE = "DataPack"
MISSING_PREV_SETTLEMENT = "prev_settlement"
MISSING_PREV_CLOSE = "prev_close"
OUTCOME_NONE, OUTCOME_UNKNOWN, OUTCOME_VOIDED, OUTCOME_EXECUTED = "none", "unknown", "voided", "executed"
MOCK_SCHEMA_VERSION = "4.3"
MOCK_NOTE = "練習模式自行模擬產生，不是主辦方檔案（見 utils/data/datapack.py build_mock_datapack）"
MOCK_CHECK_CODE = "self_estimate"
TAIPEI_TZ = timezone(timedelta(hours=8))


class DataPackError(Exception):
    """資料包不能用（格式不對、隊伍不符、前一日結算尚未產生）。"""


def datapack_dir(trade_date: str) -> Path:
    """trade_date 的資料包所在的作業日資料夾；作業日＝資料包的結算日（前一交易日）。"""

    return reports_dir_for_plan(settings.REPORTS_DIR, trade_date)


def datapack_path(trade_date: str) -> Path:
    return datapack_dir(trade_date) / f"datapack_{trade_date}.json"


def _datapack_files_in_folder(trade_date: str) -> list[Path]:
    """作業日資料夾裡 trade_date 的資料包：檔名含 datapack（不分大小寫）和交易日，含主辦方原檔名。"""

    folder = datapack_dir(trade_date)
    if not folder.exists():
        return []
    return sorted(path for path in folder.glob("*.json") if "datapack" in path.name.lower() and trade_date in path.name)


def find_archived_datapack(trade_date: str) -> Path | None:
    """先找作業日資料夾，再找 10/21 前的舊存檔位置（settings.DATAPACKS_DIR）。"""

    in_folder = _datapack_files_in_folder(trade_date)
    if in_folder:
        return in_folder[-1]
    legacy = settings.DATAPACKS_DIR / f"datapack_{trade_date}.json"
    return legacy if legacy.exists() else None


def load_datapack(path: Path) -> dict:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise DataPackError(f"讀不到資料包 {path}：{exc}") from exc


def load_archived_datapack(trade_date: str) -> dict | None:
    path = find_archived_datapack(trade_date)
    return load_datapack(path) if path else None


def archive_datapack(pack: dict) -> Path:
    """存進作業日資料夾；資料夾裡已有內容相同的資料包（例：使用者放進來的主辦方原檔）就不再寫。"""

    for existing in _datapack_files_in_folder(pack["trade_date"]):
        if load_datapack(existing) == pack:
            return existing
    path = datapack_path(pack["trade_date"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(pack, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def validate_datapack(pack: dict, team_id: str) -> list[str]:
    """檢查資料包能不能用；不能用就拋 DataPackError，可以用但有缺漏時回傳警告。"""

    if pack.get("doc_type") != DATAPACK_DOC_TYPE:
        raise DataPackError(f"doc_type 是 {pack.get('doc_type')!r}，不是 DataPack，可能下載錯檔案")
    if team_id and pack.get("team_id") != team_id:
        raise DataPackError(f"資料包隊伍是 {pack.get('team_id')}，跟設定的 TEAM_ID {team_id} 不符")
    missing = pack.get("missing") or []
    if MISSING_PREV_SETTLEMENT in missing or pack.get("account") is None or pack.get("holdings") is None:
        raise DataPackError(
            f"前一交易日的結算尚未產生（missing={missing}），account／holdings 是空的，請等結算完成後重新下載。"
        )
    for key in ("trade_date", "as_of_date", "prev_day_orders", "compliance"):
        if key not in pack:
            raise DataPackError(f"資料包缺少欄位 {key}")
    for key in ("cash", "nav_tradable"):
        if key not in pack["account"]:
            raise DataPackError(f"資料包 account 缺少欄位 {key}")

    warnings = []
    if MISSING_PREV_CLOSE in missing:
        warnings.append("資料包標示收盤價尚未匯入（prev_close），上傳後部分檢核會標為未驗")
    return warnings


def settled_date_of(pack: dict) -> str:
    """資料包部位對應的結算日；第一個交易日（as_of_date 為 null、全現金）回傳 trade_date 的前一交易日，
    讓 main.py 的「持倉須結算到前一交易日」檢查直接通過。"""

    return pack["as_of_date"] or previous_trading_day(pack["trade_date"])


def tradable_shares(pack: dict) -> dict[str, int]:
    """可交易庫存（shares > 0），也是賣出上限；只有應收配股的檔位不算。"""

    return {h["code"]: int(h["shares"]) for h in pack["holdings"] if h.get("shares", 0) > 0}


def aux_holdings_matching_pack(pack: dict, simulated_holdings: dict, pre_trade_holdings: dict) -> dict:
    """輔助欄位（成本價、持有天數、倉位標籤）逐檔挑來源：股數跟資料包對得上就用自己模擬的結算，
    對不上就沿用盤前的紀錄、持有天數 +1。

    為什麼：前一日委託結果 unknown 時，模擬照「已成交」算；如果那筆其實沒成交，模擬出來的成本價
    會讓硬停損拿錯的基準比較（#21）。反過來也不能整批沿用盤前紀錄——真的成交的減碼會丟掉
    「半倉」標籤，隔天又砍一次（10/06 修過的重複砍倉）。所以以資料包的股數當裁判，逐檔決定。
    兩邊都沒有的檔位（例如配股入帳）不放，merge_into_portfolio 會用收盤價當成本。
    """

    aux_holdings = {}
    for code, shares in tradable_shares(pack).items():
        simulated = simulated_holdings.get(code)
        if simulated is not None and int(simulated.get("shares", 0)) == shares:
            aux_holdings[code] = simulated
        elif code in pre_trade_holdings:
            pre_trade = pre_trade_holdings[code]
            aux_holdings[code] = {**pre_trade, "holding_days": pre_trade.get("holding_days", 0) + 1}
    return aux_holdings


def merge_into_portfolio(pack: dict, aux_holdings: dict) -> tuple[dict, float, float, dict[str, float]]:
    """資料包＋自己的輔助紀錄 → (持倉, 現金, 淨值, 收盤價)。

    股數、現金、淨值（nav_tradable）、收盤價以資料包為準；成本價、持有天數、倉位標籤、
    breakout_seen 從 aux_holdings（自己依實際成交算的）帶過來。資料包有、自己沒有的
    檔位（例如配股入帳），成本價先用收盤價、持有天數 0。
    """

    holdings: dict = {}
    closing_prices: dict[str, float] = {}
    for row in pack["holdings"]:
        code = row["code"]
        if row.get("close_price") is not None:
            closing_prices[code] = row["close_price"]
        shares = int(row.get("shares", 0))
        if shares <= 0:
            continue
        aux = aux_holdings.get(code, {})
        holdings[code] = {
            "shares": shares,
            "avg_cost": aux.get("avg_cost", row.get("close_price") or 0.0),
            "holding_days": aux.get("holding_days", 0),
            "position_tag": aux.get("position_tag", "Full"),
            "breakout_seen": aux.get("breakout_seen", False),
        }
        if row.get("receivable_shares"):
            holdings[code]["receivable_shares"] = int(row["receivable_shares"])
    account = pack["account"]
    return holdings, float(account["cash"]), float(account["nav_tradable"]), closing_prices


def reconcile(pack: dict, simulated_holdings: dict, simulated_cash: float, simulated_nav: float) -> list[str]:
    """自己模擬的結算 vs 資料包，列出差異（以資料包為準，差異只是提醒去查原因）。"""

    differences: list[str] = []
    official_shares = tradable_shares(pack)
    simulated_shares = {code: h["shares"] for code, h in simulated_holdings.items() if h.get("shares", 0) > 0}
    for code in sorted(set(official_shares) | set(simulated_shares)):
        official, simulated = official_shares.get(code, 0), simulated_shares.get(code, 0)
        if official != simulated:
            differences.append(f"{code} 股數：資料包 {official:,}，自己模擬 {simulated:,}")
    account = pack["account"]
    cash_gap = float(account["cash"]) - simulated_cash
    nav_gap = float(account["nav_tradable"]) - simulated_nav
    if abs(cash_gap) >= 1:
        differences.append(f"現金：資料包 {account['cash']:,.0f}，自己模擬 {simulated_cash:,.0f}（差 {cash_gap:+,.0f}）")
    if abs(nav_gap) >= 1:
        differences.append(f"淨值：資料包 {account['nav_tradable']:,.0f}，自己模擬 {simulated_nav:,.0f}（差 {nav_gap:+,.0f}）")
    return differences


def describe_prev_day_orders(pack: dict) -> str:
    orders = pack["prev_day_orders"]
    outcome = orders.get("outcome")
    if outcome == OUTCOME_VOIDED:
        return f"⚠️⚠️ 前一交易日委託整批作廢：{'、'.join(orders.get('void_reasons') or [])}"
    if outcome == OUTCOME_NONE:
        return "⚠️ 前一交易日沒有繳交（沒有委託）"
    if outcome == OUTCOME_UNKNOWN:
        return "前一交易日委託結果尚未判定"
    excluded = orders.get("excluded_codes") or []
    return f"前一交易日委託已成交" + (f"，未成交（缺均價）：{'、'.join(excluded)}" if excluded else "")


def build_mock_datapack(
    as_of_date: str,
    trade_date: str,
    cash: float,
    holdings: dict,
    closing_prices: dict[str, float],
    dplan_submitted: bool,
    unfilled_codes: list[str],
    warning_log: list[dict],
    team_id: str,
) -> dict:
    """練習模式：把自己的模擬結算照規格書的格式包成資料包。

    主辦方才知道的判定（委託整批作廢、配股配息）無法重現：outcome 只會是 none／executed，
    合規紀錄來自自己估算的警告紀錄（check_code 標成 self_estimate）。
    """

    shares_by_code = {code: h["shares"] for code, h in holdings.items() if h.get("shares", 0) > 0}
    nav_tradable = cash + sum(shares * (closing_prices.get(code) or 0.0) for code, shares in shares_by_code.items())
    pack_holdings = [
        {
            "code": code,
            "shares": shares,
            "receivable_shares": 0,
            "close_price": closing_prices.get(code),
            "tradable_weight": round(shares * closing_prices[code] / nav_tradable, 6)
            if closing_prices.get(code) and nav_tradable
            else None,
        }
        for code, shares in sorted(shares_by_code.items())
    ]
    incidents = [
        {"date": entry["date"], "check_code": MOCK_CHECK_CODE, "status": "fail", "message": "、".join(entry["reasons"])}
        for entry in warning_log
    ]
    return {
        "_NOTE": MOCK_NOTE,
        "schema_version": MOCK_SCHEMA_VERSION,
        "doc_type": DATAPACK_DOC_TYPE,
        "team_id": team_id,
        "trade_date": trade_date,
        "as_of_date": as_of_date,
        "generated_at": datetime.now(TAIPEI_TZ).isoformat(timespec="seconds"),
        "missing": [],
        "prev_day_orders": {
            "outcome": OUTCOME_EXECUTED if dplan_submitted else OUTCOME_NONE,
            "void_reasons": [],
            "excluded_codes": sorted(unfilled_codes) if dplan_submitted else [],
        },
        "account": {
            "cash": round(cash, 2),
            "cash_ratio_tradable": round(cash / nav_tradable, 6) if nav_tradable else None,
            "nav_tradable": round(nav_tradable, 2),
            "aum": round(nav_tradable, 2),
            "receivable_cash": 0.0,
            "holdings_count": len(shares_by_code),
        },
        "holdings": pack_holdings,
        "compliance": {"violations": len(incidents), "notices": 0, "incidents": incidents},
    }
