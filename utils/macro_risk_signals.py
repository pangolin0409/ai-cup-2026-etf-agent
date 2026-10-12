"""
半導體 risk-off 防禦訊號：用美股費城半導體指數(^SOX)近期走勢，提早一步判斷
「現在是不是該降低半導體曝險、把一部分資金挪去防禦性較高的電信股」。

背景跟驗證過程（詳見對話記錄，重點結論摘要在這裡，供日後維護者不用重新爬
整個對話）：

1. 美股前一交易日大跌，隔天台股確實比較容易跟跌（近5年1212個交易日驗證，
   ^SOX前一日跌超過1%時，台股當天跌的機率77%，平常只有32%）。費半跟這組
   半導體佔比35.7%的持股相關性比那斯達克/標普500/道瓊/羅素2000都高。
2. 現有持股裡，金融股在這些壞日子確實比半導體抗跌（跌幅只有三分之一），
   但金融股以外的非半導體持股（電子零組件、電腦週邊）其實跟半導體一樣慘，
   稱不上真正分散。
3. 150檔候選池裡，中華電/台灣大/遠傳（電信三雄）才是真正的避風港——
   sector_main雖然跟一些網通設備股（智邦等）同屬「通信網路業」，但
   sector_sub已經標明電信三雄是「低Beta防禦」，兩者行為完全相反，必須用
   個股白名單，不能按產業分類篩。
4. 【重要】原始設計用「單日報酬<=-1%」當觸發門檻，實測發現90%以上的觸發
   只撐一天就恢復——這代表單日報酬雜訊太重，不管門檻設多高都一樣（連
   -3%單日門檻，切換次數還是逼近觸發天數的91%）。加冷卻機制在這種高頻
   雜訊訊號上完全無效：因為觸發太頻繁，很難撐出「連續N天乾淨」的空檔讓
   機制解除，實測5天冷卻反而讓防禦模式卡住75%以上的交易日，變成常駐
   狀態，失去「只在真正危險時才防禦」的意義。
5. 改用「近5天累積報酬」取代單日報酬後，訊號才有真正的持續性（平均每次
   觸發自然持續約3天），冷卻機制接在這種訊號後面才有意義。

機制設計：平常不作用；近SOX_LOOKBACK_WINDOW_DAYS天的^SOX累積報酬跌破
SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT時觸發，觸發後至少維持
SOX_RISK_OFF_MIN_HOLD_DAYS天（重複觸發不重新計時，見
_apply_min_hold_transition()）。觸發期間：
- agents/selector.py：把排名最弱的半導體持股換成電信三雄裡還沒持有的一檔
- agents/allocator.py：半導體持股配置打五折，電信三雄保底拿到一筆配置

跨天狀態（目前是不是在防禦模式、還剩幾天冷卻）需要持久化，見
load_risk_off_state() / save_risk_off_state()，存讀模式跟
utils/single_stock_overage.py 的 overage_tracker 一致。
"""

import json

from config import settings


def load_risk_off_state() -> dict:
    """讀取跨天持久化的防禦模式狀態，檔案不存在（第一次跑）就回傳預設的
    「目前沒有觸發」狀態，不當成錯誤。
    """

    path = settings.MACRO_RISK_OFF_STATE_PATH
    if not path.exists():
        return {"active": False, "hold_days_remaining": 0}
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def save_risk_off_state(state: dict) -> None:
    settings.MACRO_RISK_OFF_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    settings.MACRO_RISK_OFF_STATE_PATH.write_text(
        json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def fetch_sox_cumulative_return(as_of_date: str) -> tuple[float | None, str | None]:
    """近SOX_LOOKBACK_WINDOW_DAYS個美股交易日的^SOX累積報酬（複利，不是
    單純加總），只用「嚴格早於as_of_date」的美股交易日——美股收盤時刻換算
    成台灣時間，落在台灣日曆日as_of_date的清晨，早於台股開盤，用這個時間
    點的資料不是look-ahead。

    回傳 (累積報酬%, 最後一根美股K棒日期)。日期給 D-Plan 的 SOX 來源標
    content_as_of 用（見 utils/dplan_writer.py）。

    抓不到資料（網路問題、yfinance回傳空值）回傳 (None, None)，呼叫端要把None當
    「本次無法判斷，視為沒有觸發」處理，不能讓整條pipeline因為這個外部
    訊號掛掉——跟 stock_selection 查無資料就不給正面判斷是同一個保守原則。
    """

    import pandas as pd
    import yfinance as yf

    try:
        history = yf.Ticker("^SOX").history(period="2mo")
    except Exception:  # noqa: BLE001 - 外部API失敗要能優雅退回，不中斷pipeline
        return None, None

    if history.empty:
        return None, None

    close_price = history["Close"]
    close_price.index = close_price.index.tz_localize(None).normalize()
    daily_return_pct = close_price.pct_change().dropna() * 100

    as_of_timestamp = pd.Timestamp(as_of_date)
    prior_returns = daily_return_pct[daily_return_pct.index < as_of_timestamp]
    if len(prior_returns) < settings.SOX_LOOKBACK_WINDOW_DAYS:
        return None, None

    recent_returns = prior_returns.iloc[-settings.SOX_LOOKBACK_WINDOW_DAYS :]
    cumulative_return_pct = ((1 + recent_returns / 100).prod() - 1) * 100
    return float(cumulative_return_pct), recent_returns.index[-1].date().isoformat()


def _apply_min_hold_transition(raw_triggered: bool, active: bool, hold_days_remaining: int) -> tuple[bool, int]:
    """進場即觸發（單次判定為True就能進），出場要撐過min_hold_days天沒有
    新觸發才解除；重複觸發不重新計時（見模組說明第4點：高頻訊號上重新
    計時會讓防禦模式卡死）。
    """

    if raw_triggered and not active:
        return True, settings.SOX_RISK_OFF_MIN_HOLD_DAYS
    if not raw_triggered and active:
        remaining = hold_days_remaining - 1
        return remaining > 0, remaining
    return active, hold_days_remaining


def evaluate_semiconductor_risk_off(as_of_date: str, state: dict) -> dict:
    """今天是否處於半導體risk-off防禦模式，以及更新後要持久化的狀態。

    Returns:
        {
            "active": bool,  # 今天Selector/Allocator要不要套用防禦調整
            "updated_state": {"active": bool, "hold_days_remaining": int}，
            "sox_cumulative_return_pct": float | None,
            "sox_as_of_date": str | None,  # 最後一根美股K棒日期，D-Plan 引用 SOX 時標時點用
            "raw_triggered": bool,  # 今天原始訊號本身有沒有觸發（調試/報告用）
        }
    """

    sox_cumulative_return_pct, sox_as_of_date = fetch_sox_cumulative_return(as_of_date)
    raw_triggered = (
        sox_cumulative_return_pct is not None
        and sox_cumulative_return_pct <= settings.SOX_CUMULATIVE_DECLINE_THRESHOLD_PCT
    )

    active, hold_days_remaining = _apply_min_hold_transition(
        raw_triggered, state.get("active", False), state.get("hold_days_remaining", 0)
    )

    return {
        "active": active,
        "updated_state": {"active": active, "hold_days_remaining": hold_days_remaining},
        "sox_cumulative_return_pct": sox_cumulative_return_pct,
        "sox_as_of_date": sox_as_of_date,
        "raw_triggered": raw_triggered,
    }
