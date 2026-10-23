"""
Strategist Agent - 根據技術面規則生成買賣信號

硬停損（strategist.txt 類型 1）spec 明講「必須執行，不容商量」，所以這支股票
的 SELL 決定永遠由 code 直接下、不經過 LLM，LLM 完全沒有否決權。除此之外的
股票（要不要 BUY / HOLD / SELL、要不要因為訊號不穩定而觀望），把算好的技術
指標和候選 SELL 類型當參考資料交給 LLM 判斷、寫理由；LLM 不可用或輸出沒過
schema 驗證時，退回 generate_signal_for_stock() 這個純規則版本。

【2026-09-28 換手率修正】用真實8天log重放驗證過（見
commit 13233bc 的 strategist_turnover_backtest.py，8天內SELL次數從32次降到18次）：
- 超買偵測從「K > 90分位線」改用布林通道%B（見evaluate_overbought_sell()），
  K是0-100的有界指標，強勢股一旦發動很容易長期貼著90分位線鈍化，布林通道
  相對均價±標準差算，沒有這個天花板問題。判斷式進一步改成「曾經站上通道、
  現在跌回通道內」才賣，不是「今天站上就賣」——強勢股常態性貼著上軌走
  （walking the band），站上去是動能延續訊號，太早賣會錯過後面漲幅，真正
  該賣的時機是突破失敗、價格縮回去的那一刻。
- 「曾經站上通道」用持久化旗標 breakout_seen 記錄（見 HoldingInfo 的說明），
  不是只比較「昨天vs今天」這一天的窗口——2026-09-28邊界案例修正：如果只看
  相鄰兩天，大跌日gate關閉那天發生的穿透（今天跌回通道內）會被永久漏接，
  因為gate重開後系統只會拿「新的昨天」跟「今天」比，看不到gate關閉那天
  真正發生過的穿越。breakout_seen不管gate開不開，每天都要更新（見
  build_stock_features()），才能跨過gate關閉的天數正確累積「有沒有站上過」
  這個觀察，觸發後（訊號被消費掉）才清空。
- 新增「倉位標籤」狀態機（POSITION_TAG_FULL / POSITION_TAG_HALF_HOLD）：
  同一筆部位的超買理由只會觸發一次賣出，觸發後標籤變Half_Hold，之後同一個
  理由不再重複觸發，直到整筆部位出清、重新進場才reset回Full。這是因為診斷
  發現換手率的大宗來源不是「賣出後很快買回」，是「同一檔股票連續好幾天都被
  判定超買，每天都再賣一次50%」。觸發後一樣會把標籤設成Half_Hold——
  2026-09-28邊界案例修正：如果沒同步更新，一筆已經被趨勢反轉賣掉一半的
  部位，股價反彈站上布林通道又跌回來時會被誤判成全新的Full部位，再被超買
  規則砍一次剩25%，見generate_signal_by_rules()的說明。
- 【2026-10-06修正】趨勢反轉（死叉）原本「觸發條件」故意不看position_tag
  （理由是死叉每天都要重新判斷），但這個設計沒想到的後果是：只要MA20<MA60
  連續好幾天沒解除，SELL_50_PERCENT會每天對「當天剩餘部位」再砍一次，
  複利衰減下來幾天內就幾乎歸零——用軌道A真實資料驗證過，3檔持股被這樣
  連續6天砍倉，帳面少賺約3,343萬元，其中台光電甚至是股價在漲的情況下被
  砍到剩1%。修法：evaluate_trend_reverse_sell()現在SELL_50_PERCENT這一檔
  也檢查position_tag，已經是Half_Hold就不再重複觸發；但KD也死叉的
  SELL_100_PERCENT升級不受這個限制（那是新資訊帶來的風險升級，不是對同
  一個理由的重複觸發）。
- 新增最短持有天數（settings.MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL）：
  剛買進的部位，持有天數不夠就不執行超買/趨勢反轉這兩種技術性賣出（硬停損
  不受影響），避免訊號還沒穩定就被洗掉。
"""

import json

from config import settings
from agents.base_agent import BaseAgent
from utils.llm.gemini_client import GeminiClient
from utils.llm.prompt_loader import load_prompt_text
from utils.rules.reentry_cooldown import is_in_reentry_cooldown, update_reentry_cooldown_tracker
from utils.rules.trade_limit_writers import current_weights_of, strategist_limits
from utils.runtime.state_manager import PipelineState
from utils.llm.validator import validate_strategist_llm_output

BUY, HOLD, SELL = "BUY", "HOLD", "SELL"

HARD_STOP_LOSS = "HARD_STOP_LOSS"
OVERBOUGHT = "OVERBOUGHT"
TREND_REVERSE = "TREND_REVERSE"

POSITION_TAG_FULL = "Full"
POSITION_TAG_HALF_HOLD = "Half_Hold"

STRATEGIST_PROMPT_PATH = settings.PROMPTS_DIR / "strategist.txt"


def evaluate_buy_conditions(indicators: dict) -> dict:
    """買入條件（3 個全滿足才生成 BUY）。"""

    return {
        "golden_cross_strong": indicators["MA20"] > indicators["MA60"] * settings.MA_GOLDEN_CROSS_STRONG_RATIO,
        "bullish_momentum": indicators["K"] > indicators["D"],
        "not_overbought": indicators["bb_pct_b"] <= settings.BUY_MAX_PCT_B,
    }


def confirm_buy_state(raw_buy_states: list[bool], confirm_days: int) -> bool:
    """連續確認：當天條件跟目前狀態不同，要連續 confirm_days 天都不同才切換。

    raw_buy_states 由舊到新（每天「三項條件是否全成立」）；第一天直接當起始狀態。
    """

    confirmed_state = raw_buy_states[0]
    streak_value, streak_length = None, 0
    for raw_state in raw_buy_states:
        streak_length = streak_length + 1 if raw_state == streak_value else 1
        streak_value = raw_state
        if raw_state != confirmed_state and streak_length >= confirm_days:
            confirmed_state = raw_state
    return confirmed_state


def decide_buy_signal(indicators: dict) -> bool:
    """今天要不要給 BUY：三項買入條件連續 BUY_SIGNAL_CONFIRM_DAYS 天成立才從 HOLD 轉 BUY，
    連續同樣天數不成立才從 BUY 轉 HOLD（#6，見 settings 的回放比較）。

    indicators["indicator_history"]：前幾天的指標（由舊到新，不含今天）。沒有歷史時退回只看今天。
    """

    history = indicators.get("indicator_history", [])[-settings.SIGNAL_HISTORY_DAYS:]
    raw_buy_states = [all(evaluate_buy_conditions(day).values()) for day in [*history, indicators]]
    return confirm_buy_state(raw_buy_states, settings.BUY_SIGNAL_CONFIRM_DAYS)


def evaluate_hard_stop_loss(pnl_pct: float, position_tag: str) -> dict | None:
    """類型 1 - 硬停損：跌幅 > -5% 賣 50%，跌幅 > -7% 全賣。必須執行，不受大跌日特殊處理影響，也不經過 LLM。

    -5% 減碼只對 Full 部位做一次（#25）：賣出不改 avg_cost，不擋的話賠幅一直在 -5%
    以下，每天都再砍一半——跟 2026-10-06 修過的死叉複利砍倉是同一個結構。已經減碼過
    （Half_Hold，不管當初是停損、超買還是死叉）就只剩 -7% 全賣。
    """

    if pnl_pct <= settings.HARD_STOP_LOSS_FULL_TRIGGER_PCT:
        return {"execution": "SELL_100_PERCENT", "sell_amount": 1.0, "confidence": 0.95}
    if position_tag == POSITION_TAG_HALF_HOLD:
        return None
    if pnl_pct <= settings.HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT:
        return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.95}
    return None


def evaluate_overbought_sell(indicators: dict, is_held: bool, position_tag: str, breakout_seen: bool) -> dict | None:
    """類型 2 - 超買賣出：需已持股、這筆部位還沒因為超買被trim過
    （position_tag == Full）、持有期間曾經觀察到站上過布林通道上軌
    （breakout_seen == True），而且現在跌回通道內，才觸發，賣 50%。

    2026-09-28再修正：不是「今天站上通道就賣」——強勢股常態性貼著上軌走
    （業界說法叫walking the band），站上去本身是動能延續訊號，太早賣會錯過
    後面的漲幅；真正該賣的時機是突破失敗、價格縮回通道內的那一刻，才是
    確認反轉，不是突破當下。已經是Half_Hold代表這個理由已經用過一次，不
    重複觸發（見模組開頭的修正說明）。

    breakout_seen 是持久化旗標（不是只比較昨天vs今天），才能跨過大跌日
    gate關閉的天數正確累積「有沒有站上過通道」這個觀察，見模組開頭的邊界
    案例修正說明。
    """

    crossed_back_inside = breakout_seen and indicators["bb_pct_b"] <= settings.BB_OVERBOUGHT_PCT_B_THRESHOLD
    if is_held and position_tag == POSITION_TAG_FULL and crossed_back_inside:
        return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.70}
    return None


def evaluate_trend_reverse_sell(indicators: dict, is_held: bool, position_tag: str) -> dict | None:
    """類型 3 - 趨勢反轉：MA 死叉先賣 50%，若 K 也死叉再賣 50%（等於全賣）。

    2026-10-06修正（見對話中用軌道A真實資料量化出的bug）：MA死叉這個「觸發
    條件」本身是持續性狀態（只要MA20<MA60沒解除，天天都成立），原本沒有檢查
    position_tag，等於同一個死叉理由每天都能重新賣掉「當天剩餘部位」的50%，
    連續幾天下來是複利衰減，會把一筆部位砍到幾乎歸零——即使股價本身在漲
    （均線結構還沒轉強）也一樣被砍。實測3檔（文曄/藥華藥/台光電）連續6個
    交易日被複利砍倉，帳面少賺約3,343萬元。

    修法：SELL_50_PERCENT這一檔（第一次死叉的初始減碼）才檢查position_tag，
    已經是Half_Hold（代表這個死叉理由已經用過一次）就不再重複砍——跟超買
    規則現在的行為一致。SELL_100_PERCENT（K也死叉，確認全面反轉）**不**受
    這個限制，因為那是新資訊（KD從沒死叉變成死叉），是合理的風險升級，不是
    對同一個理由的重複觸發，而且部位整個出清後position_tag本來就不會再被
    讀到。
    """

    if not is_held:
        return None
    ma_dead_cross = indicators["MA20"] < indicators["MA60"]
    if not ma_dead_cross:
        return None
    kd_also_reversed = indicators["K"] < indicators["D"]
    if kd_also_reversed:
        return {"execution": "SELL_100_PERCENT", "sell_amount": 1.0, "confidence": 0.65}
    if position_tag == POSITION_TAG_HALF_HOLD:
        return None
    return {"execution": "SELL_50_PERCENT", "sell_amount": settings.SELL_HALF_POSITION_RATIO, "confidence": 0.60}


def classify_buy_confidence(buy_conditions: dict) -> float:
    """信號強度評分：依滿足的條件數映射到信心度區間（規則版 fallback 用）。"""

    conditions_met_count = sum(buy_conditions.values())
    return {3: 0.90, 2: 0.65, 1: 0.45, 0: 0.20}[conditions_met_count]


def decide_buy_block_reason(is_held: bool, position_tag: str, in_reentry_cooldown: bool) -> str | None:
    """賣後記憶（#25）：BUY 信號成立，但這檔剛賣過，今天不准買。回傳原因，沒擋就回 None。"""

    if not is_held and in_reentry_cooldown:
        return f"全賣後 {settings.REENTRY_COOLDOWN_TRADING_DAYS} 個交易日內不買回"
    half_hold_add_on_blocked = settings.HALF_HOLD_ADD_ON_POLICY == settings.HALF_HOLD_ADD_ON_BLOCK
    if is_held and position_tag == POSITION_TAG_HALF_HOLD and half_hold_add_on_blocked:
        return "已減碼過（Half_Hold），不再加碼"
    return None


def build_stock_features(
    code: str, indicators: dict, holding: dict | None, is_large_decline_day: bool,
    in_reentry_cooldown: bool = False,
) -> dict:
    """算數步驟：幫一支股票算出 LLM 判斷所需的所有數字依據（不含最終決策）。"""

    is_held = holding is not None
    holding_days = holding["holding_days"] if holding else 0
    position_tag = holding.get("position_tag", POSITION_TAG_FULL) if holding else POSITION_TAG_FULL
    breakout_seen = holding.get("breakout_seen", False) if holding else False
    pnl_pct = 0.0
    if holding and holding["avg_cost"]:
        # order_sizing_close（前一日收盤價）：寫D-Plan當下（T-1晚上）能看到的最新價格，
        # 不能用 close（date當天自己的收盤價）——那個要等date收盤後才存在，寫決策的
        # 當下用不到，見 utils/data/market_data.py 的欄位說明。
        pnl_pct = (indicators["order_sizing_close"] - holding["avg_cost"]) / holding["avg_cost"]

    # breakout_seen 每天都要更新，不管技術性賣出閘門開不開（見模組開頭邊界
    # 案例修正說明）——大跌日gate關閉那天如果股價正好站上通道，這個觀察還是
    # 要記下來，等gate重開才不會漏接後續的「跌回通道內」確認訊號。
    breakout_seen = breakout_seen or (indicators["bb_pct_b"] > settings.BB_OVERBOUGHT_PCT_B_THRESHOLD)

    # 最短持有天數（見模組開頭2026-09-28修正說明）：剛買進、持有天數不夠的部位，
    # 大跌日以外再加一種情況不檢查超買/趨勢反轉——跟大跌日一樣，都是「這兩種
    # 技術性賣出候選整個不計算」，硬停損不受影響（呼叫端另外處理，不在這裡）。
    technical_sell_blocked = is_large_decline_day or (
        is_held and holding_days < settings.MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL
    )

    buy_conditions = evaluate_buy_conditions(indicators)
    overbought_candidate = (
        evaluate_overbought_sell(indicators, is_held, position_tag, breakout_seen)
        if not technical_sell_blocked else None
    )
    trend_reverse_candidate = (
        evaluate_trend_reverse_sell(indicators, is_held, position_tag) if not technical_sell_blocked else None
    )

    buy_block_reason = decide_buy_block_reason(is_held, position_tag, in_reentry_cooldown)

    return {
        "indicators": indicators,
        "is_held": is_held,
        "holding_days": holding_days,
        "position_tag": position_tag,
        "breakout_seen": breakout_seen,  # 已經套用今天的觀察，下游直接拿這個值當持久化基準
        "pnl_pct": round(pnl_pct, 4),
        "buy_conditions": buy_conditions,
        "buy_conditions_met_count": sum(buy_conditions.values()),
        "buy_signal_active": decide_buy_signal(indicators) and buy_block_reason is None,
        "buy_block_reason": buy_block_reason,
        "overbought_sell_candidate": overbought_candidate,
        "trend_reverse_sell_candidate": trend_reverse_candidate,
    }


def _describe_conditions(indicators: dict, conditions: dict, met: bool) -> list[str]:
    labels = {
        "golden_cross_strong": f"MA20 ({indicators['MA20']}) > MA60 ({indicators['MA60']}) x 1.01",
        "bullish_momentum": f"K ({indicators['K']}) > D ({indicators['D']})",
        "not_overbought": f"%B ({indicators['bb_pct_b']}) <= {settings.BUY_MAX_PCT_B}",
    }
    return [f"{labels[name]} {'✓' if met else '✗'}" for name, value in conditions.items() if value == met]


def generate_signal_by_rules(code: str, features: dict) -> dict:
    """規則版 fallback：純粹依照【核心規則】決定 action（不含硬停損，那個在呼叫端已經處理）。"""

    indicators = features["indicators"]
    holding_days = features["holding_days"]
    is_held = features["is_held"]
    holding_status = f"HELD_{holding_days}_DAYS" if is_held else "NOT_HELD"

    if features["overbought_sell_candidate"]:
        execution = features["overbought_sell_candidate"]
        # 超買賣出是「倉位標籤」狀態機唯一會把標籤從Full改成Half_Hold的地方
        # （見模組開頭2026-09-28修正說明）——這裡才是真正觸發trim的事件，
        # 不是每次評估都要改。breakout_seen在這裡也要清空：這次的「站上通道
        # →跌回來」已經被拿來當理由賣出了，訊號消費完畢，不能繼續留著讓
        # 下一輪又誤判成「還沒處理過的穿透」。
        return _build_sell_result(
            holding_status, holding_days, OVERBOUGHT, execution, features["pnl_pct"],
            "（規則版）%B超買且已持股", POSITION_TAG_HALF_HOLD, breakout_seen=False,
        )

    if features["trend_reverse_sell_candidate"]:
        execution = features["trend_reverse_sell_candidate"]
        # 2026-10-06修正：evaluate_trend_reverse_sell()現在會檢查position_tag，
        # 已經是Half_Hold時SELL_50_PERCENT不會再被觸發（見該函式的說明），
        # 這裡能走到的只會是「第一次死叉」或「KD也死叉的SELL_100_PERCENT
        # 升級」，兩種情況都要把標籤設成Half_Hold——SELL_50_PERCENT是這個
        # 死叉理由第一次用掉，之後股價反彈站上布林通道又跌回來時，不能被
        # 超買規則誤判成「這是一筆全新的Full部位」再砍一次50%變成剩25%
        # （見2026-09-28邊界案例修正）；SELL_100_PERCENT時部位整個出清、
        # 標籤本來就不會再被讀到，設成Half_Hold沒有副作用。breakout_seen
        # 跟趨勢反轉無關，原樣帶下去（不消費，不重置）。
        return _build_sell_result(
            holding_status, holding_days, TREND_REVERSE, execution, features["pnl_pct"],
            "（規則版）MA 死叉趨勢反轉", POSITION_TAG_HALF_HOLD, breakout_seen=features["breakout_seen"],
        )

    buy_conditions = features["buy_conditions"]
    confidence = classify_buy_confidence(buy_conditions)
    is_held = features["is_held"]
    if features["buy_signal_active"]:
        action = BUY
        reasoning = f"（規則版）三項買入條件皆滿足，信心度 {confidence:.2f}"
        # 新進場（原本沒持股）才重置成Full／清空breakout_seen；已持股的加碼
        # 不動這兩個狀態，因為這筆部位本質上還是同一筆、不是全新進場（見
        # 模組開頭說明）。例外是 rearm 實驗組（#25），見 _rearms_on_buy()。
        resets_state = not is_held or _rearms_on_buy(features)
        position_tag = POSITION_TAG_FULL if resets_state else features["position_tag"]
        breakout_seen = False if resets_state else features["breakout_seen"]
    elif features.get("buy_block_reason") and decide_buy_signal(indicators):
        action = HOLD
        reasoning = f"（規則版）三項買入條件皆滿足，但{features['buy_block_reason']}"
        position_tag = features["position_tag"]
        breakout_seen = features["breakout_seen"]
    else:
        action = HOLD
        reasoning = f"（規則版）未同時滿足買入條件，維持觀望，信心度 {confidence:.2f}"
        position_tag = features["position_tag"]
        breakout_seen = features["breakout_seen"]

    return {
        "action": action,
        "confidence": confidence,
        "holding_status": holding_status,
        "holding_days": holding_days,
        "position_tag": position_tag,
        "breakout_seen": breakout_seen,
        "conditions_met": _describe_conditions(indicators, buy_conditions, met=True),
        "conditions_missing": _describe_conditions(indicators, buy_conditions, met=False),
        "reasoning": reasoning,
        "risk_notes": "無特別風險",
    }


def _rearms_on_buy(features: dict) -> bool:
    """rearm 實驗組（#25）：已減碼過的持股又出現 BUY，加碼時把超買／死叉減碼重新打開。

    不重新打開的話，加碼後的部位只剩 -7% 停損保護（練習期 2449 加碼 4 天後 -9.85% 出場）。
    """

    is_rearm_policy = settings.HALF_HOLD_ADD_ON_POLICY == settings.HALF_HOLD_ADD_ON_REARM
    return is_rearm_policy and features.get("is_held", False) and features.get("position_tag") == POSITION_TAG_HALF_HOLD


def _build_sell_result(
    holding_status: str, holding_days: int, sell_type: str, execution: dict, pnl_pct: float,
    reasoning: str, position_tag: str, breakout_seen: bool,
) -> dict:
    return {
        "action": SELL,
        "confidence": execution["confidence"],
        "holding_status": holding_status,
        "holding_days": holding_days,
        "sell_type": sell_type,
        "execution": execution["execution"],
        "position_action": {
            "sell_amount": execution["sell_amount"],
            "hold_amount": round(1 - execution["sell_amount"], 2),
        },
        "position_tag": position_tag,
        "breakout_seen": breakout_seen,
        "pnl_pct": round(pnl_pct, 4),
        "reasoning": reasoning,
        "risk_notes": "停損/反轉訊號，優先處理",
    }


def _sell_amount_from_execution(execution: str) -> float:
    """把 execution 標籤換算成 sell_amount 比例——這是唯一解的算術，交給 code。"""

    if execution == "SELL_100_PERCENT":
        return 1.0
    if execution == "SELL_50_PERCENT":
        return settings.SELL_HALF_POSITION_RATIO
    return settings.SELL_HALF_POSITION_RATIO  # 無法辨識的標籤，保守處理成只減碼一半，不整個賣光


MISSING_MARKET_DATA_REASONING = "持股缺行情（停牌、資料源失敗或代號變更），無法計算損益與停損，維持原部位，待人工確認"


def build_missing_market_data_hold(holding: dict) -> dict:
    """持股抓不到行情（#29）：沒有股價就算不出損益，停損本來就無法檢查——強制 HOLD、不下單，
    由事件檔 HOLDING_MARKET_DATA_MISSING 報警讓人處理。原本整檔跳過，持股留著卻沒有任何信號。
    """

    return {
        "action": HOLD,
        "confidence": 0.0,
        "holding_status": f"HELD_{holding.get('holding_days', 0)}_DAYS",
        "holding_days": holding.get("holding_days", 0),
        "position_tag": holding.get("position_tag", POSITION_TAG_FULL),
        "breakout_seen": holding.get("breakout_seen", False),
        "market_data_missing": True,
        "conditions_met": [],
        "conditions_missing": [],
        "reasoning": MISSING_MARKET_DATA_REASONING,
        "risk_notes": "缺行情，停損無法檢查",
    }


def _ensure_position_action(signal: dict) -> dict:
    """圍籬：LLM 只會照 prompts/strategist.txt 給 execution 字串標籤（例如
    "SELL_50_PERCENT"），不會自己再算出 Allocator 真正要用的
    position_action.sell_amount——這是刻意設計成這樣（LLM 選標籤即可，換算
    是唯一解，不該也不用讓 LLM 重算一次徒增出錯機會），但漏了補上這一步，
    導致 apply_signal_adjustment() 讀 position_action 直接 KeyError 崩潰。
    規則版 fallback 的 _build_sell_result() 已經內建這個欄位，這裡對它是 no-op。
    """

    if signal.get("action") != SELL:
        return signal
    if "sell_amount" in signal.get("position_action", {}):
        return signal
    sell_amount = _sell_amount_from_execution(signal.get("execution", ""))
    signal = dict(signal)
    signal["position_action"] = {"sell_amount": sell_amount, "hold_amount": round(1 - sell_amount, 2)}
    return signal


def _ensure_position_tag(signal: dict, features: dict) -> dict:
    """圍籬：跟 _ensure_position_action() 同一個道理，但補的是倉位標籤——
    prompts/strategist.txt 沒有教 LLM 這個機制，LLM 決定的結果不會有
    position_tag 欄位，沒補上的話 portfolio_writer.compute_next_holdings()
    就沒依據能正確把標籤持久化到下一天。規則版 fallback 的
    generate_signal_by_rules()／硬停損的 _build_sell_result() 都已經內建
    這個欄位，這裡對它們是 no-op。

    LLM 判斷SELL且sell_type是OVERBOUGHT或TREND_REVERSE都變Half_Hold（見
    generate_signal_by_rules()的趨勢反轉分支說明——賣掉的部位不管理由是
    超買還是死叉都已經不是原本的Full部位了，不標記的話之後會被超買規則
    誤判成全新部位再砍一次）；BUY且原本沒持股（新進場）才重置成Full；其他
    情況原樣帶入目前的標籤，不擅自改動。
    """

    if "position_tag" in signal:
        return signal
    signal = dict(signal)
    if signal.get("action") == SELL and signal.get("sell_type") in (OVERBOUGHT, TREND_REVERSE):
        signal["position_tag"] = POSITION_TAG_HALF_HOLD
    elif signal.get("action") == BUY and (not features.get("is_held", False) or _rearms_on_buy(features)):
        signal["position_tag"] = POSITION_TAG_FULL
    else:
        signal["position_tag"] = features.get("position_tag", POSITION_TAG_FULL)
    return signal


def _ensure_breakout_seen(signal: dict, features: dict) -> dict:
    """圍籬：跟 _ensure_position_tag() 同一個道理，補的是 breakout_seen
    這個持久化旗標（見模組開頭邊界案例修正說明）。LLM決定SELL+OVERBOUGHT
    時要清空（這次的穿透訊號已經被拿來當賣出理由，消費掉了）；BUY且原本
    沒持股（新進場）也要清空；其他情況原樣帶入features裡「已經套用今天
    觀察」的breakout_seen（build_stock_features()已經處理過每天都要更新
    這件事，這裡不用再判斷一次）。
    """

    if "breakout_seen" in signal:
        return signal
    signal = dict(signal)
    if signal.get("action") == SELL and signal.get("sell_type") == OVERBOUGHT:
        signal["breakout_seen"] = False
    elif signal.get("action") == BUY and (not features.get("is_held", False) or _rearms_on_buy(features)):
        signal["breakout_seen"] = False
    else:
        signal["breakout_seen"] = features.get("breakout_seen", False)
    return signal


ALL_BUY_CONDITIONS_MET = {"golden_cross_strong": True, "bullish_momentum": True, "not_overbought": True}
CONFIRMED_BUY_CONFIDENCE = classify_buy_confidence(ALL_BUY_CONDITIONS_MET)  # 0.90


def _ensure_confirmed_buy_confidence(signal: dict, features: dict) -> dict:
    """確認是 BUY 就給固定信心度（#27 ③）：信心度跟著確認後的狀態，不跟當天條件數跳。"""

    if not settings.CONFIRMED_BUY_CONFIDENCE_ENABLED:
        return signal
    if signal.get("action") != BUY or not features.get("buy_signal_active"):
        return signal
    return {**signal, "confidence": CONFIRMED_BUY_CONFIDENCE}


def _strip_indicator_history(stock_features: dict) -> dict:
    """提示詞不放前幾天的指標：確認結果已經算成 buy_signal_active，省 token、避免 LLM 自己重算。"""

    stripped = {}
    for code, features in stock_features.items():
        indicators = {k: v for k, v in features["indicators"].items() if k != "indicator_history"}
        stripped[code] = {**features, "indicators": indicators}
    return stripped


def _ensure_buy_hold_follows_confirmation(signal: dict, features: dict) -> dict:
    """BUY／HOLD 一律照程式算好的 buy_signal_active（#6）：LLM 只寫理由，不改方向。

    SELL 不動（超買／趨勢反轉的取捨仍由 LLM 判斷）；硬停損沒有 features，也不動。
    有超買或死叉賣出候選、LLM 決定先不賣而給 HOLD 時，維持 HOLD（#30）：
    超買候選跟 BUY 共用 %B ≤ 1 那條線（#25），不擋的話「先不賣」會被校正成「加碼」。
    """

    if signal.get("action") not in (BUY, HOLD) or "buy_signal_active" not in features:
        return signal
    has_sell_candidate = bool(features.get("overbought_sell_candidate") or features.get("trend_reverse_sell_candidate"))
    if signal["action"] == HOLD and has_sell_candidate:
        return signal
    confirmed_action = BUY if features["buy_signal_active"] else HOLD
    if signal["action"] == confirmed_action:
        return signal
    corrected = dict(signal)
    corrected["action"] = confirmed_action
    corrected["reasoning"] = (
        f"{signal.get('reasoning', '')}（系統依連續 {settings.BUY_SIGNAL_CONFIRM_DAYS} 天確認規則校正為 {confirmed_action}）"
    )
    return corrected


def _available_sell_types(features: dict) -> list[str]:
    """今天程式算出的技術性賣出候選，順序比照規則版：超買優先、再來死叉。"""

    candidates = ((OVERBOUGHT, "overbought_sell_candidate"), (TREND_REVERSE, "trend_reverse_sell_candidate"))
    return [sell_type for sell_type, key in candidates if features.get(key)]


def ensure_sell_has_candidate(signal: dict, features: dict) -> tuple[dict, str | None]:
    """LLM 的 SELL 必須對應程式算出的賣出候選；回傳 (校正後訊號, 校正說明或 None)。

    validator 只查格式，不知道候選。沒候選的 SELL（含大跌日、未滿最短持有天數）改成 HOLD。
    sell_type 沒填或對不上候選時，補成候選的類型：_ensure_position_tag 只把超買／死叉標成
    Half_Hold，沒類型的 SELL 會留著 Full，同一理由隔天還會再砍一次。
    硬停損、缺行情 HOLD 沒有 features，不動。
    """

    if signal.get("action") != SELL or not features:
        return signal, None
    available = _available_sell_types(features)
    if not available:
        corrected = {k: v for k, v in signal.items() if k not in ("sell_type", "execution", "position_action")}
        corrected["action"] = HOLD
        corrected["reasoning"] = f"{signal.get('reasoning', '')}（今天沒有超買或死叉賣出候選，系統校正為 HOLD）"
        return corrected, "LLM 給 SELL 但沒有賣出候選，改成 HOLD"
    if signal.get("sell_type") in available:
        return signal, None
    note = f"LLM 的 SELL sell_type={signal.get('sell_type')!r} 對不上候選，補成 {available[0]}"
    return {**signal, "sell_type": available[0]}, note


def ensure_no_buy_with_sell_candidate(signal: dict, features: dict) -> tuple[dict, str | None]:
    """有超買或死叉賣出候選時不加碼：BUY 改成 HOLD；回傳 (校正後訊號, 校正說明或 None)。

    買進確認成立＋有賣出候選會同時發生：超買候選跟 BUY 共用 %B ≤ 1 那條線（#25）。
    規則版遇到候選一律先賣，不會給 BUY；LLM 可以決定先不賣（#30 保留 HOLD），
    但不能反過來加碼，否則同一天的賣出理由被忽略、部位還變大。
    倉位標籤與 breakout_seen 拿掉，交給 _ensure_position_tag／_ensure_breakout_seen 依 HOLD 重填，
    避免沿用 BUY 才有的「新進場重置」。
    """

    available = _available_sell_types(features)
    if signal.get("action") != BUY or not available:
        return signal, None
    corrected = {k: v for k, v in signal.items() if k not in ("position_tag", "breakout_seen")}
    corrected["action"] = HOLD
    corrected["reasoning"] = f"{signal.get('reasoning', '')}（今天有 {'、'.join(available)} 賣出候選，系統校正為 HOLD、不加碼）"
    return corrected, f"LLM 給 BUY 但有 {'、'.join(available)} 賣出候選，改成 HOLD"


def build_strategist_prompt(stock_features: dict, market_condition: dict) -> str:
    base_prompt = load_prompt_text(str(STRATEGIST_PROMPT_PATH))
    context = {"stocks": _strip_indicator_history(stock_features), "market_condition": market_condition}
    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】（硬停損已由系統直接執行，不在這份清單內，不用你判斷）\n"
        f"{json.dumps(context, ensure_ascii=False, indent=2)}\n\n"
        "請針對 stocks 裡的每一支股票，輸出 signal_analysis（每檔都要有 action / confidence / "
        "holding_status / holding_days / reasoning），格式比照【輸出 JSON】範例。"
    )


def _build_market_summary(signal_analysis: dict, is_large_decline_day: bool, index_change_pct: float) -> dict:
    buy_count = sum(1 for s in signal_analysis.values() if s["action"] == BUY)
    sell_count = sum(1 for s in signal_analysis.values() if s["action"] == SELL)
    hold_count = len(signal_analysis) - buy_count - sell_count
    return {
        "total_stocks": len(signal_analysis),
        "buy_count": buy_count,
        "hold_count": hold_count,
        "sell_count": sell_count,
        "market_condition": "LARGE_DECLINE" if is_large_decline_day else "NORMAL",
        "large_decline_alert": is_large_decline_day,
        "summary": (
            f"今日 BUY {buy_count} 支、HOLD {hold_count} 支、SELL {sell_count} 支"
            f"（大盤 {index_change_pct:+.1%}）。"
        ),
    }


def half_hold_codes_blocked_from_adding(current_holdings: dict) -> set[str]:
    """已減碼過（Half_Hold）且 HALF_HOLD_ADD_ON_POLICY 禁止加碼的持股，寫進限制帳。"""

    if settings.HALF_HOLD_ADD_ON_POLICY != settings.HALF_HOLD_ADD_ON_BLOCK:
        return set()
    return {
        code for code, holding in current_holdings.items()
        if holding.get("shares", 0) > 0 and holding.get("position_tag") == POSITION_TAG_HALF_HOLD
    }


def drop_unrequested_codes(signals: dict, requested_codes: set[str]) -> tuple[dict, list[str]]:
    """只留送給 LLM 判斷的代號。validator 只檢查有沒有缺，不擋多回的；
    多回的代號若是停損股或沒分析過的股票，會被當成正式訊號往下游送。"""

    kept = {code: signal for code, signal in signals.items() if code in requested_codes}
    return kept, sorted(set(signals) - requested_codes)


def merge_signals(llm_or_fallback_signals: dict, forced_decisions: dict) -> dict:
    """合併 LLM／規則版訊號與程式強制的決定（硬停損、缺行情 HOLD），強制決定放後面。

    強制決定是系統規則，不經 LLM 判斷；同一代號兩邊都有時必須以它為準，
    LLM 不能把停損改成 HOLD 或 BUY。"""

    return {**llm_or_fallback_signals, **forced_decisions}


class StrategistAgent(BaseAgent):
    name = "strategist"

    def __init__(self, gemini_client: GeminiClient | None = None) -> None:
        self.gemini_client = gemini_client or GeminiClient()

    def run(self, state: PipelineState) -> dict:
        market_data = state["market_data"]
        current_holdings = state["current_holdings"]
        market_condition = state["market_condition"]
        is_large_decline_day = market_condition.get("is_large_decline", False)
        reentry_cooldown_tracker = state.get("reentry_cooldown_tracker", {})
        today = state.get("date")

        forced_decisions: dict[str, dict] = {}
        stock_features: dict[str, dict] = {}

        # 不能只處理今天 Selector 選中的股票：現在持有、但今天沒被選中的股票
        # （例如技術面轉差被刷掉）一樣需要出場判斷，否則會變成永遠賣不掉的孤兒部位。
        # 候補股也要有信號：Allocator 補檔數時依信號挑，不能買沒分析過的股票。
        codes_needing_signal = (
            set(state["selected_stocks"]) | set(state.get("bench_stocks", [])) | set(current_holdings.keys())
        )

        for code in codes_needing_signal:
            indicators = market_data.get(code)
            if not indicators:
                if code in current_holdings:
                    forced_decisions[code] = build_missing_market_data_hold(current_holdings[code])
                continue  # 候選股缺行情直接跳過（#29 不處理）
            holding = current_holdings.get(code)
            in_cooldown = bool(today) and is_in_reentry_cooldown(code, reentry_cooldown_tracker, today)
            features = build_stock_features(code, indicators, holding, is_large_decline_day, in_cooldown)

            hard_stop = (
                evaluate_hard_stop_loss(features["pnl_pct"], features["position_tag"]) if features["is_held"] else None
            )
            if hard_stop:
                holding_status = f"HELD_{features['holding_days']}_DAYS"
                # 停損減碼後標成 Half_Hold（#25），-5% 才不會每天再砍一次；breakout_seen 跟停損無關，原樣帶下去
                forced_decisions[code] = _build_sell_result(
                    holding_status, features["holding_days"], HARD_STOP_LOSS, hard_stop, features["pnl_pct"],
                    f"硬停損強制執行，損益 {features['pnl_pct']:+.1%}（系統規則，不經過 LLM 判斷）",
                    POSITION_TAG_HALF_HOLD, features["breakout_seen"],
                )
            else:
                stock_features[code] = features

        decision_sources = dict(state.get("decision_sources", {}))
        errors = list(state.get("errors", []))

        if stock_features:
            prompt = build_strategist_prompt(stock_features, market_condition)
            fallback_fn = lambda: {  # noqa: E731
                "signal_analysis": {
                    code: generate_signal_by_rules(code, features)
                    for code, features in stock_features.items()
                }
            }
            schema_validator = lambda result: validate_strategist_llm_output(  # noqa: E731
                result, set(stock_features.keys())
            )
            result, source = self.gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)
            decision_sources["strategist"] = source
            llm_or_fallback_signals, unrequested_codes = drop_unrequested_codes(
                result["signal_analysis"], set(stock_features)
            )
            if unrequested_codes:
                errors.append(f"strategist：LLM 回傳未送審的代號 {unrequested_codes}，已丟棄")
        else:
            llm_or_fallback_signals = {}
            decision_sources["strategist"] = "no_stocks_to_decide"

        def _apply_guard(guard, code: str, signal: dict, features: dict) -> dict:
            signal, correction = guard(signal, features)
            if correction:
                errors.append(f"strategist：{code} {correction}")
            return signal

        def _finalize_signal(code: str, signal: dict) -> dict:
            features = stock_features.get(code, {})
            # 有候選的 BUY 要在確認校正之前攔：確認校正把 BUY 改 HOLD 時會沿用 BUY 帶來的倉位標籤
            signal = _apply_guard(ensure_no_buy_with_sell_candidate, code, signal, features)
            signal = _ensure_buy_hold_follows_confirmation(signal, features)
            # 沒候選的 SELL 要在確認校正之後攔：只退到 HOLD，不會被確認規則翻成 BUY
            signal = _apply_guard(ensure_sell_has_candidate, code, signal, features)
            signal = _ensure_confirmed_buy_confidence(signal, features)
            signal = _ensure_position_tag(signal, features)
            signal = _ensure_breakout_seen(signal, features)
            return _ensure_position_action(signal)

        signal_analysis = {
            code: _finalize_signal(code, signal)
            for code, signal in merge_signals(llm_or_fallback_signals, forced_decisions).items()
        }

        market_summary = _build_market_summary(
            signal_analysis, is_large_decline_day, market_condition.get("index_change_pct", 0.0)
        )

        return {
            "trade_limits": strategist_limits(
                signal_analysis,
                current_weights_of(current_holdings, market_data, state.get("account_value", 0.0)),
                half_hold_codes_blocked_from_adding(current_holdings),
            ),
            "signal_analysis": signal_analysis,
            "market_summary": market_summary,
            "decision_sources": decision_sources,
            "errors": errors,
            "reentry_cooldown_tracker": (
                update_reentry_cooldown_tracker(reentry_cooldown_tracker, signal_analysis, today)
                if today else reentry_cooldown_tracker
            ),
        }
