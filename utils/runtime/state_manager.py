"""
State 管理

定義貫穿整個 LangGraph pipeline 的 PipelineState。

除了最初需求（見 docs/adr/0001）定義的欄位，這裡額外加了幾個「訂單管理用」欄位，並在下面的
「MVP 擴充欄位」區塊註明原因，避免之後看程式碼的人誤以為是 spec 遺漏。
"""

from datetime import datetime
from typing import Annotated, Literal, Optional, TypedDict

from utils.rules.trade_limits import append_limits


class HoldingInfo(TypedDict):
    """單一持股的明細。

    spec 4.1 的 current_holdings 只寫 {stock_code: shares}，但 Strategist 的
    硬停損規則（strategist.txt 類型 1）需要「持股跌幅」，跌幅要靠買入成本
    才能算，所以這裡把每筆持股擴充成 shares + avg_cost + holding_days。

    position_tag（2026-09-28新增，見agents/strategist.py換手率修正說明）：
    "Full" 或 "Half_Hold"，記錄這筆部位有沒有已經因為超買被減碼過一次——
    避免同一個超買理由對同一筆部位反覆觸發。讀取舊格式（沒有這個欄位）的
    持倉快照時要用 .get("position_tag", "Full") 退回預設值，不能假設一定
    存在。

    breakout_seen（2026-09-28再新增，處理邊界案例）：持有期間有沒有觀察到
    股價站上過布林通道上軌（%B > 1.0）的持久化旗標。超買賣出的觸發條件是
    「曾經站上通道、現在跌回通道內」，這個旗標要「每天」更新（不管當天
    Strategist的技術性賣出閘門開不開），不然大跌日gate關閉那天發生的穿透，
    等gate重開後會因為只比較「昨天vs今天」而永久漏接（見
    agents/strategist.py evaluate_overbought_sell() 的說明）。讀取舊格式
    （沒有這個欄位）時用 .get("breakout_seen", False) 退回預設值。
    """

    shares: int
    avg_cost: float
    holding_days: int
    position_tag: str
    breakout_seen: bool


class MarketCondition(TypedDict):
    """大盤狀況，供 Strategist（大跌日特殊處理）與 Risk Checker（市場環境適應性）使用。"""

    index_change_pct: float  # 大盤當日漲跌幅（例：-0.032 代表跌 3.2%）
    is_large_decline: bool
    volatility_level: Literal["LOW", "NORMAL", "HIGH"]


class PipelineState(TypedDict, total=False):
    """系統全局狀態。"""

    # 基礎信息
    date: str
    account_value: float
    current_cash: float
    current_holdings: dict  # {stock_code: HoldingInfo}

    # 市場數據
    market_data: dict  # {stock_code: {MA20, MA60, K, D, K_90_percentile, K_10_percentile, bb_pct_b, bb_pct_b_prev, close}}
    market_condition: MarketCondition
    candidate_pool: list  # 候選股池（含產業別）
    historical_return: dict  # {stock_code: {return_pct, trades}}，方案A報酬優先策略：選股排序、配置權重的依據
    active_etf_holdings: dict  # {etf_code: {stock_code: weight}}，主動型 ETF 持股（每日自動更新，至少前 15 大），供 Compliance Checker 算 Active Share
    overage_tracker: dict  # {stock_code: {"over_since": "YYYY-MM-DD"}}，單股超限5天寬限期的跨天追蹤紀錄
    reentry_cooldown_tracker: dict  # {stock_code: "YYYY-MM-DD"}，全賣日期，冷卻期內不准買回（#25，見 utils/rules/reentry_cooldown.py）

    # 半導體 risk-off 防禦訊號（見 utils/data/macro_risk_signals.py 的模組說明）：
    # {"active": bool, "sox_cumulative_return_pct": float | None, "sox_as_of_date": str | None, "raw_triggered": bool}
    # Selector/Allocator 只讀 active，其餘欄位是給報告書/除錯用的佐證資訊。
    semiconductor_risk_off: dict

    # True＝只寫 D-Plan（main.py，T 開盤前執行）：不抓 T 當天的成交均價／收盤價，
    # 交易成本、現金估算一律用前日收盤價。main.py 一律傳 True；False 只剩
    # strategy_replay.py 回放 10/12 拆分前的舊日誌（當時當場用 T 日均價結算）
    plan_only: bool

    # 當天限制帳（ADR-0013）：各節點只回傳自己新增的筆，append_limits 依序併入、只增不改
    trade_limits: Annotated[list, append_limits]

    # Agent 輸出
    selected_stocks: list
    # 候補名單：Strategist 會分析，但一般配置不給錢；只在檔數不足 20 檔時給 Allocator 補股用
    bench_stocks: list
    stock_details: dict
    selection_summary: str
    risk_notes: str

    signal_analysis: dict
    market_summary: dict

    allocation_plan: dict
    allocation_summary: dict
    adjustment_history: dict
    basic_check: dict

    risk_assessment: dict
    compliance_check: dict

    final_decision: dict
    final_report: str

    # 反饋循環控制（對應 spec 4.4／4.5）
    risk_attempt: int
    compliance_attempt: int
    selector_attempt: int
    # 重選時 Selector 要多補幾檔：Allocator 讓步後仍不足 20 檔的缺額（orchestrator.prepare_reselection_node）
    stock_count_shortfall: int

    # MVP 擴充欄位：LangGraph 的條件邊只能看 state，所以需要一個欄位記錄
    # 「這一輪 Allocator 重新配置，是為了回應 Risk Checker 還是 Compliance Checker
    # 的反饋」，決定 Allocator 執行完之後要繞回哪一個檢查節點。
    # spec 4.4 文字敘述隱含了這個路由邏輯，但沒有定義對應欄位，這裡補上。
    pending_feedback_source: Optional[Literal["risk", "compliance"]]

    # 每個「可能由 LLM 決策」的 Agent，這次實際是誰做的決定：
    # "llm" / "fallback_no_llm"（沒有 API key）/ "fallback_invalid_output"（LLM 輸出不合格退回規則邏輯）
    decision_sources: dict

    # 歷史記錄
    feedback_history: list
    errors: list


def create_initial_state(
    date: str,
    account_value: float,
    current_cash: float,
    current_holdings: dict,
    candidate_pool: list,
    historical_return: dict | None = None,
    active_etf_holdings: dict | None = None,
    overage_tracker: dict | None = None,
    reentry_cooldown_tracker: dict | None = None,
    semiconductor_risk_off: dict | None = None,
    plan_only: bool = False,
) -> PipelineState:
    """建立一個全新的 pipeline 起始狀態。"""

    return PipelineState(
        date=date,
        account_value=account_value,
        current_cash=current_cash,
        current_holdings=current_holdings,
        market_data={},
        market_condition=MarketCondition(
            index_change_pct=0.0, is_large_decline=False, volatility_level="NORMAL"
        ),
        candidate_pool=candidate_pool,
        historical_return=historical_return or {},
        active_etf_holdings=active_etf_holdings or {},
        overage_tracker=overage_tracker or {},
        reentry_cooldown_tracker=reentry_cooldown_tracker or {},
        semiconductor_risk_off=semiconductor_risk_off or {"active": False, "sox_cumulative_return_pct": None, "raw_triggered": False},
        plan_only=plan_only,
        trade_limits=[],
        selected_stocks=[],
        bench_stocks=[],
        stock_details={},
        selection_summary="",
        risk_notes="",
        signal_analysis={},
        market_summary={},
        allocation_plan={},
        allocation_summary={},
        adjustment_history={},
        risk_assessment={},
        compliance_check={},
        final_decision={},
        final_report="",
        risk_attempt=0,
        compliance_attempt=0,
        selector_attempt=0,
        stock_count_shortfall=0,
        pending_feedback_source=None,
        decision_sources={},
        feedback_history=[],
        errors=[],
    )


def apply_node_update(state: dict, update: dict) -> dict:
    """把一個節點的輸出併進 state，跟 LangGraph 一樣套 reducer：帳本附加，其他欄位覆寫。

    main.py 用 stream 逐節點累積 state，直接 dict.update 會讓帳本只剩最後一個節點寫的筆。
    """

    merged = {**state, **update}
    if "trade_limits" in update:
        merged["trade_limits"] = append_limits(state.get("trade_limits"), update["trade_limits"])
    return merged


def now_iso() -> str:
    """回傳目前時間的 ISO 字串，統一給 Logger／Agent 的時間戳記使用。"""

    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")
