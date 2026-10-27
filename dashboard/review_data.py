"""
復盤分頁的資料整理：跨天故事線、當天的決策傳導（觀察 → 推論 → 決策）、個股多空卡。

不做什麼：不畫圖（dashboard/review.py）；只讀 reports/、logs/ 的既有檔案，不改任何東西。
上游：D-Plan（reports/{作業日}/D-Plan_*.json）、每日日誌（logs/[test/]daily_log_<交易日>.json）。
下游：dashboard/review.py。
"""

from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from config import settings
from dashboard.data_access import read_json
from strategy_replay import last_agent_output

MACRO_TOPICS = ("tw_market", "us_market", "earnings_call")  # 傳導圖第一層預設只放總經與法說會
STOCK_OBSERVATIONS_NODE = "個股技術面"
BUY_ACTIONS = ("BUY", "ADD")
SELL_ACTIONS = ("TRIM", "SELL_ALL")
UNKNOWN_SECTOR = "未分類"
ARCHIVED_PRACTICE = "練習封存（9/21–10/23）"


@dataclass(frozen=True)
class ReviewSource:
    """一條故事線讀哪裡：D-Plan 所在的 reports 目錄、日誌目錄。"""

    label: str
    reports_dir: Path
    logs_dir: Path


def review_sources() -> dict[str, ReviewSource]:
    """正式、練習各一條；開賽前的練習封存另列。封存內 10/21 帳本重設過，線在那天會斷。"""

    root = settings.PROJECT_ROOT
    return {
        "正式": ReviewSource("正式", root / "reports", root / "logs"),
        "練習": ReviewSource("練習", root / "reports" / "test", root / "logs" / "test"),
        ARCHIVED_PRACTICE: ReviewSource(ARCHIVED_PRACTICE, root / "reports" / "test_archive_1023", root / "logs" / "test_archive_1023"),
    }


def list_dplans(source: ReviewSource) -> dict[str, Path]:
    """{交易日: D-Plan 路徑}，由舊到新；作業日資料夾與根目錄平放的舊檔都算（不往 test/ 等子模式下鑽）。"""

    if not source.reports_dir.exists():
        return {}
    found = {}
    for path in [*source.reports_dir.glob("D-Plan_*.json"), *source.reports_dir.glob("20??-??-??/D-Plan_*.json")]:
        trade_date = path.stem.rsplit("_", 1)[-1]
        found[trade_date] = path
    return dict(sorted(found.items()))


def load_dplan(path: Path) -> dict | None:
    return read_json(path)


def load_day_log(source: ReviewSource, trade_date: str) -> dict | None:
    return read_json(source.logs_dir / f"daily_log_{trade_date}.json")


def planned_weights(daily_log: dict | None) -> dict[str, float]:
    """當天送出的目標權重 {代號: 權重}，只算委託後有持股的（target_shares > 0）。"""

    plan = last_agent_output((daily_log or {}).get("events", []), "allocator").get("allocation_plan", {})
    return {code: item["final_allocation"] for code, item in plan.items() if item.get("target_shares", 0) > 0}


def signal_confidences(daily_log: dict | None) -> dict[str, float]:
    """Strategist 給每檔的信心度 {代號: 0–1}；D-Plan 本身沒有這個欄位。"""

    signals = last_agent_output((daily_log or {}).get("events", []), "strategist").get("signal_analysis", {})
    return {code: signal["confidence"] for code, signal in signals.items() if signal.get("confidence") is not None}


def build_storyline(dplans: dict[str, dict]) -> pd.DataFrame:
    """每天一列：市場研判、操作姿態、淨買賣意圖、目標現金區間、買賣筆數、研判邏輯與反方訊號。"""

    rows = []
    for trade_date, dplan in dplans.items():
        view, decisions = dplan["market_view"], dplan["decisions"]
        low, high = view["posture"]["target_cash_pct_range"]
        rows.append({
            "交易日": trade_date,
            "regime": view["regime"],
            "stance": view["stance"],
            "淨買賣": view["posture"]["net_exposure_intent"],
            "現金區間": f"{low:.1%}–{high:.1%}",
            "買進筆數": sum(1 for d in decisions if d["action"] in BUY_ACTIONS),
            "賣出筆數": sum(1 for d in decisions if d["action"] in SELL_ACTIONS),
            "研判邏輯": view["logic"],
            "反方訊號": view.get("counter_evidence") or "",
        })
    return pd.DataFrame(rows)


def sector_weight_history(weights_by_date: dict[str, dict[str, float]], universe: dict) -> pd.DataFrame:
    """長表 [交易日, 產業, 權重]，給堆疊面積圖；現金＝1 − 股票權重合計，也算一個產業。

    產業取官方 150 檔名單的 sector；名單外的代號歸「未分類」。
    """

    rows = []
    for trade_date, weights in weights_by_date.items():
        by_sector: dict[str, float] = {}
        for code, weight in weights.items():
            sector = universe.get(code, {}).get("sector") or UNKNOWN_SECTOR
            by_sector[sector] = by_sector.get(sector, 0.0) + weight
        by_sector["現金"] = max(1.0 - sum(weights.values()), 0.0)
        rows += [{"交易日": trade_date, "產業": sector, "權重": weight} for sector, weight in by_sector.items()]
    return pd.DataFrame(rows, columns=["交易日", "產業", "權重"])


def _decision_label(decision: dict, universe: dict, action_labels: dict) -> str:
    name = universe.get(decision["ticker"], {}).get("name", "")
    action = action_labels.get(decision["action"], decision["action"])
    return f"{decision['ticker']} {name}｜{action} → {decision['target_weight']:.1%}"


def _observation_node(observation: dict) -> str:
    if observation["topic"] in MACRO_TOPICS:
        return f"{observation['obs_id']} {observation['statement'][:28]}"
    return STOCK_OBSERVATIONS_NODE


def _inference_node(inference: dict) -> str:
    return f"{inference['inf_id']} {(inference.get('conclusion') or inference['logic'])[:24]}"


def build_transmission_graph(dplan: dict, universe: dict, action_labels: dict) -> dict:
    """桑基圖三層：觀察 → 推論 → 決策（只畫有交易的決策）。

    個股技術面觀察收成一個節點，否則第一層幾十個節點看不清；總經與法說會各自一個節點。
    每條線帶 action（決定顏色）與 tooltip（推論的推導或結論）。

    Returns:
        {"nodes": [{"name", "layer", "tooltip"}], "links": [{"source", "target", "value", "action", "tooltip"}]}
    """

    observations = {o["obs_id"]: o for o in dplan["observations"]}
    inferences = {i["inf_id"]: i for i in dplan["inferences"]}
    nodes: dict[str, dict] = {}
    links: dict[tuple[str, str], dict] = {}

    def add_node(name: str, layer: int, tooltip: str) -> None:
        nodes.setdefault(name, {"name": name, "layer": layer, "tooltip": tooltip})

    def add_link(source: str, target: str, action: str, tooltip: str) -> None:
        link = links.setdefault((source, target), {"source": source, "target": target, "value": 0, "action": action, "tooltip": tooltip})
        link["value"] += 1
        if link["action"] != action:
            link["action"] = "MIXED"

    for decision in dplan["decisions"]:
        decision_node = _decision_label(decision, universe, action_labels)
        add_node(decision_node, 2, decision.get("risk_check") or "")
        for inf_id in decision["inference_refs"]:
            inference = inferences.get(inf_id)
            if inference is None:
                continue
            inference_node = _inference_node(inference)
            add_node(inference_node, 1, inference["logic"])
            add_link(inference_node, decision_node, decision["action"], inference.get("conclusion") or inference["logic"])
            for obs_id in inference["premise_refs"]:
                observation = observations.get(obs_id)
                if observation is None:
                    continue
                observation_node = _observation_node(observation)
                add_node(observation_node, 0, observation["statement"] if observation_node != STOCK_OBSERVATIONS_NODE else "個股均線、KD、布林等技術指標")
                add_link(observation_node, inference_node, decision["action"], inference["logic"])
    return {"nodes": list(nodes.values()), "links": list(links.values())}


def build_stock_card(chain: dict, confidence: float | None) -> dict:
    """個股多空卡：支持理由（推論的推導）對上反方訊號，附信心度。

    chain 是 data_access.build_reasoning_chain() 的輸出；不動的持股沒有決策，支持欄放不動的理由。
    """

    supports = [inference["logic"] for inference in chain["inferences"]]
    risks = [inference["counter_evidence"] for inference in chain["inferences"] if inference.get("counter_evidence")]
    if chain["decision"] is None and chain["no_trade_reason"]:
        supports = [chain["no_trade_reason"], *supports]
    order = chain["order"]
    return {
        "action": chain["action"],
        "shares": order["shares"] if order else 0,
        "side": order["side"] if order else None,
        "target_weight": chain["decision"]["target_weight"] if chain["decision"] else None,
        "supports": supports,
        "risks": risks,
        "confidence": confidence,
    }
