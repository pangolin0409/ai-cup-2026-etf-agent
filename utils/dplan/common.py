"""
D-Plan 各模組共用的常數、輸入、時間格式、截斷與錯誤型別。

不變量：時間一律台北時區、offset 帶冒號（+08:00），否則官方 schema 拒收。
"""

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

TAIPEI_TZ = timezone(timedelta(hours=8))

BUY, ADD, TRIM, SELL_ALL = "BUY", "ADD", "TRIM", "SELL_ALL"
ORDER_BUY, ORDER_SELL = "BUY", "SELL"

# 官方 schema 的字數限制：太短/太長都會被結構層拒收
INFERENCE_LOGIC_MIN_LENGTH = 20
INFERENCE_LOGIC_MAX_LENGTH = 1000
COUNTER_EVIDENCE_MAX_LENGTH = 500
SHORT_TEXT_MAX_LENGTH = 300  # no_trade_decision.reason、decision.risk_check、order.derivation_detail


class DPlanValidationError(Exception):
    """D-Plan 送出前驗證沒過時拋出，列出每一條沒通過的原因。"""


@dataclass(frozen=True)
class DPlanInputs:
    """組 D-Plan 需要的全部輸入：final_state 的欄位＋讀檔得到的評分、選股背景。

    relevant_codes：目前持股＋這次要買進的股票，排序過，ID 才會照固定順序產生。
    layer3_entries：relevant_codes 裡有 Layer3 白話總結的股票。
    semiconductor_codes：候選池裡屬於半導體產業的股票。
    """

    date: str
    relevant_codes: list[str]
    market_data: dict
    market_condition: dict
    stock_details: dict
    signal_analysis: dict
    allocation_plan: dict
    allocation_summary: dict
    account_value: float
    semiconductor_risk_off: dict
    active_etf_holdings: dict
    layer2_scores: dict[str, float]
    layer3_entries: dict[str, dict]
    semiconductor_codes: set[str]


def _to_iso(moment: datetime) -> str:
    """官方 timestamp 格式要求 offset 帶冒號（+08:00）；strftime 的 %z 只會給 +0800，
    會被 schema 拒收，所以一律走 isoformat。"""

    return moment.isoformat(timespec="seconds")


def now_taipei_iso() -> str:
    return _to_iso(datetime.now(TAIPEI_TZ))


def _iso_at_taipei(date: str, time_str: str = "13:30:00") -> str:
    """交易日 + 台北時間某個時刻，組成官方要求的 ISO 格式（含 +08:00 offset）。"""

    naive = datetime.strptime(f"{date} {time_str}", "%Y-%m-%d %H:%M:%S")
    return _to_iso(naive.replace(tzinfo=TAIPEI_TZ))


def _truncate(text: str, max_length: int) -> str:
    if len(text) <= max_length:
        return text
    return text[: max_length - 1] + "…"
