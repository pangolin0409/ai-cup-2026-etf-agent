"""
Strategist 換手率診斷 + 規則修正驗證（2026-09-28）

背景：D-Plan觀察到8個交易日（9/14~9/22）換手率偏高，懷疑是 agents/strategist.py
的規則集裡幾個門檻沒有緩衝區：
- BUY 三條件是嚴格 AND（golden_cross_strong + bullish_momentum + not_overbought），
  K/D 每天都在動，臨界值附近來回穿越就天天切換 BUY/HOLD。
- 超買賣出只看單一門檻「K > K_90_percentile」，跟 BUY 的「not_overbought：
  K < K_90_percentile」是同一條線的鏡像，零緩衝，K 值貼著這條線震盪時會反覆
  「超買賣出→隔天不超買又買回」。
- 沒有最短持有天數，昨天才 BUY、今天訊號一翻就能立刻 SELL。

這裡直接用 logs/daily_log_*.json 裡「當天實際跑出來的」K/D/MA20/MA60/
K_90_percentile 真實指標（不用重新抓yfinance、不用重新算技術指標，避免
重算跟production對不起來），從9/14當天真實的持股狀態（holding_status/
holding_days/pnl_pct，直接讀log，不用猜）當重放起點，分別重放「現狀規則」
vs「加了超買滯後區間＋趨勢反轉緩衝＋最短持有天數」的修正規則，逐日決策、
統計「進場」（NOT_HELD→BUY，真正開新倉）跟「賣出」事件數，量化兩者差異。

【方法論調整記錄】第一版用「乾淨空手起點」重放，結果超買/趨勢反轉賣出幾乎
測不到（8天內剛買的部位很難走到死叉），但真實log顯示趨勢反轉賣出占SELL的
15/26、是最大宗來源——用空手起點會系統性低估這兩種訊號的影響，所以改成
用真實9/14的持股狀態當起點（avg_cost用「9/14收盤價 ÷ (1+pnl_pct)」反推，
這是pnl_pct定義本身的唯一解，不是猜測）。另外「BUY次數」原本統計成
「action==BUY的天數」，但buy_conditions不看is_held，已持股的股票只要條件
持續成立就會天天顯示BUY，這不是真正的「進場」，改成只算NOT_HELD→BUY的
轉換次數，才對得上使用者說的「35進」這種以「新開倉次數」為單位的換手率
概念。

範圍限制：
- market_data（load_market_data agent的輸出）涵蓋的股票範圍比當天
  signal_analysis（Selector套用當日安全閥後才會出現）更廣，這裡直接拿
  market_data當「當天candidate清單」的替代品，可能包含少數當天其實被
  Selector的超買/近3日重挫安全閥排除掉的股票——這對驗證Strategist規則本身
  的效果影響很小（Selector的超買排除條件本來就跟這裡Option A想解決的問題
  高度重疊），但不是100%精確重現Selector的每日過濾。
- 硬停損（HARD_STOP_LOSS）不受Option A/B影響，兩個版本用同一組硬停損門檻，
  差異只會出現在超買賣出、趨勢反轉賣出、BUY三條件這幾項。

用法：
    python3 agents/strategist_turnover_backtest.py
"""

import json
import sys
from datetime import date as date_cls
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import pandas as pd  # noqa: E402
import yfinance as yf  # noqa: E402

from utils.official_universe import load_official_stock_universe  # noqa: E402

REPO_ROOT = Path(__file__).resolve().parent.parent
LOGS_DIR = REPO_ROOT / "logs"

LOG_DATES = [
    "2026-09-14", "2026-09-15", "2026-09-17", "2026-09-18",
    "2026-09-19", "2026-09-20", "2026-09-21", "2026-09-22",
]

BUY, HOLD, SELL = "BUY", "HOLD", "SELL"
HARD_STOP_LOSS = "HARD_STOP_LOSS"
OVERBOUGHT = "OVERBOUGHT"
TREND_REVERSE = "TREND_REVERSE"

# --- 跟 config/settings.py 同一組現行規則常數（照抄，不 import settings 是
# 為了不牽動這個獨立驗證腳本以外的任何東西） ---
MA_GOLDEN_CROSS_STRONG_RATIO = 1.01
HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT = -0.05
HARD_STOP_LOSS_FULL_TRIGGER_PCT = -0.07

# --- 修正版規則的新參數（先用合理的初始猜測值，這次驗證完再決定要不要調） ---
OVERBOUGHT_REENTRY_BUFFER = 0.10  # 要跌破「90分位 x (1-此值)」才解除超買鎖定，不是一跌破90分位線就能買回
DEATH_CROSS_SELL_THRESHOLD_RATIO = 0.99  # MA20 < MA60 x 此值 才觸發趨勢反轉賣出（原本是 < 1.0 零緩衝）
MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL = 3  # 持有未滿此天數，超買/趨勢反轉賣出先不執行（硬停損不受影響）

# 方案C（出場冷卻期）：診斷發現真正的大宗來源不是「賣出後很快買回」（round
# trip再進場8天內只發生1次），而是「同一檔股票連續好幾天都被判定超買，
# 每天都再賣一次50%」（見對話：9檔股票貢獻19次超買賣出，其中4904、3702
# 各被連續觸發4次）——Option A的滯後區間只影響「賣出後多快能重新買回」，
# 對這個「同一部位反覆被trim」的模式沒有直接作用，需要額外加冷卻期：
# 剛因超買/趨勢反轉被賣過，N天內不再重新評估同一檔的這兩種技術性賣出。
COOLDOWN_DAYS_AFTER_TECHNICAL_SELL = 3

# 方案D（倉位標籤狀態機）：使用者提出的C方案變體，不用「固定天數」冷卻，
# 改用「部位狀態」——每筆部位預設「Full」，第一次超買觸發賣50%、標籤改成
# 「Half_Hold」，之後只要還是Half_Hold就整個跳過超買規則（不管過了幾天），
# 直到部位重新變回「Full」（全部出清後重新進場）才會reset。比固定天數冷卻
# 更貼近語意：不是「等時間過去」，是「這筆倉位已經減碼過一次了，同一個理由
# 不會再減第二次」。
POSITION_TAG_FULL = "Full"
POSITION_TAG_HALF_HOLD = "Half_Hold"

# 方案E（布林通道%B取代K值判斷超買）：使用者指出KD指標有0-100的天花板，
# 飆股一旦發動，K值很容易長期貼著90分位線「鈍化」，導致「超買」訊號對強勢股
# 幾乎天天成立，不是真的每天都有新的超買資訊。布林通道用「收盤價相對20日
# 均價±2個標準差」的相對位置（%B），比較不會有這種天花板鈍化問題——股價要
# 真的持續遠離均價才會一直維持高%B，不像K值是「有界指標」，波動大的股票
# 很容易撞到上限後卡住。
#
# 【2026-09-28再修正】超買賣出的觸發條件不是「今天站上通道就賣」，是「曾經
# 站上通道、現在跌回通道內」才賣——強勢股常態性貼著上軌走（walking the
# band），站上去本身是動能延續訊號，太早賣會錯過後面漲幅；真正該賣的時機
# 是突破失敗、價格縮回去的那一刻，才是確認反轉，不是突破當下。這是比原本
# 「>1.0現在就賣」更嚴格的子集合（要先站上去、還要再跌回來），理論上SELL
# 次數會比原本的E版本更少。
#
# 【2026-09-28邊界案例修正】「曾經站上通道」不是只比較「昨天vs今天」這一天
# 的窗口，是用持久化旗標 breakout_seen（跟CodeState.position_tag同一個
# 模式）：不管大跌日gate開不開，每天都要更新這個觀察，觸發後才清空——不然
# 大跌日gate關閉那天發生的穿透，等gate重開後只比較「新的昨天vs今天」會永久
# 漏接，見agents/strategist.py evaluate_overbought_sell()的同步修正。
BB_WINDOW = 20  # 跟現有MA20同一個窗口長度，方便比較
BB_STD_MULTIPLIER = 2.0
BB_OVERBOUGHT_PCT_B_THRESHOLD = 1.0  # %B > 1.0 代表收盤價已經站上上軌
BB_FETCH_START = "2026-07-15"  # 給20日滾動窗口足夠緩衝，抓到9/14前有完整20天資料
BB_FETCH_END = "2026-09-23"


def load_daily_logs() -> dict:
    """讀 8 天的真實 daily_log，取出每天的 market_data（真實技術指標）+
    strategist 的 signal_analysis（用來還原第一天的真實持股狀態當重放起點）。
    """

    daily = {}
    for date in LOG_DATES:
        path = LOGS_DIR / f"daily_log_{date}.json"
        with open(path, encoding="utf-8") as f:
            events = json.load(f)["events"]
        market_data = next(
            e for e in events if e["type"] == "AGENT_EXECUTION" and e["agent"] == "load_market_data"
        )["output_summary"]["market_data"]
        strategist_output = next(
            e for e in events if e["type"] == "AGENT_EXECUTION" and e["agent"] == "strategist"
        )["output_summary"]
        signal_analysis = strategist_output["signal_analysis"]
        # 大跌日（見 agents/strategist.py build_stock_features()）超買/趨勢反轉
        # 候選訊號整個不計算，只剩硬停損還會執行——直接讀log裡真實算出來的
        # large_decline_alert，不用自己重算大盤漲跌幅門檻。
        is_large_decline_day = strategist_output["market_summary"]["large_decline_alert"]
        daily[date] = {
            "market_data": market_data,
            "signal_analysis": signal_analysis,
            "is_large_decline_day": is_large_decline_day,
        }
    return daily


def _ticker_symbol(code: str, official_universe: dict) -> str:
    market_type = official_universe.get(code, {}).get("market_type", "上市")
    suffix = ".TWO" if market_type == "上櫃" else ".TW"
    return f"{code}{suffix}"


def fetch_bbands_pct_b(codes: list[str]) -> dict[str, dict[str, float]]:
    """抓每檔股票的真實歷史收盤價，算20日布林通道%B，回傳 {code: {date: pct_b}}。

    跟production的K/MA同一個慣例：只能用「嚴格早於當天」的收盤價（見
    utils/market_data.py _calculate_indicators() 的 strictly_before_date），
    不能用當天自己的收盤價，避免用到還沒發生的資料。「曾經站上過通道」的
    跨天記憶交給 CodeState.breakout_seen 在 replay() 逐日更新，這裡只需要
    回傳每天單一的%B值（見上方邊界案例修正說明）。
    """

    official_universe = load_official_stock_universe()
    result: dict[str, dict[str, float]] = {}

    for code in codes:
        ticker_symbol = _ticker_symbol(code, official_universe)
        try:
            history = yf.Ticker(ticker_symbol).history(
                start=BB_FETCH_START, end=BB_FETCH_END, auto_adjust=False
            )
            history = history.dropna(subset=["Close"])
        except Exception:  # noqa: BLE001
            continue
        if history.empty:
            continue

        sma = history["Close"].rolling(window=BB_WINDOW).mean()
        std = history["Close"].rolling(window=BB_WINDOW).std()
        upper_band = sma + BB_STD_MULTIPLIER * std
        lower_band = sma - BB_STD_MULTIPLIER * std
        pct_b = (history["Close"] - lower_band) / (upper_band - lower_band)

        index_dates = history.index.date
        per_date: dict[str, float] = {}
        for log_date in LOG_DATES:
            target_date = date_cls.fromisoformat(log_date)
            strictly_before = pct_b[index_dates < target_date]
            if strictly_before.empty:
                continue
            value = strictly_before.iloc[-1]
            if pd.notna(value):
                per_date[log_date] = float(value)
        result[code] = per_date

    return result


class CodeState:
    """單一股票在重放過程中的持股狀態（兩個版本各自維護一份獨立的state）。"""

    def __init__(self) -> None:
        self.is_held = False
        self.avg_cost: float | None = None
        self.holding_days = 0
        self.overbought_lockout = False  # 只有use_hysteresis版本會用到
        self.has_exited_before = False  # 用來判斷「新進場」是不是「出場後又買回」的round trip
        self.cooldown_remaining = 0  # 只有use_cooldown版本會用到：剛被technical sell後還要再等幾天
        self.position_tag = POSITION_TAG_FULL  # 只有use_position_tag版本會用到
        self.breakout_seen = False  # 只有use_bbands版本會用到：持有期間有沒有觀察到站上過通道（見邊界案例修正說明）


def seed_initial_states(daily: dict) -> dict[str, CodeState]:
    """用第一天（9/14）真實的 holding_status/holding_days/pnl_pct 還原重放起點，
    而不是假裝所有股票都從空手開始——見檔案開頭【方法論調整記錄】。

    breakout_seen 起點一律False（沒有9/14之前的真實%B歷史可以還原「當時
    有沒有觀察到站上過通道」），這是既有的、已接受的簡化限制，跟avg_cost
    反推同一類——只影響起點當下的估計，不影響後續用真實指標算出的訊號。
    """

    first_day = LOG_DATES[0]
    first_day_signals = daily[first_day]["signal_analysis"]
    first_day_market = daily[first_day]["market_data"]

    states: dict[str, CodeState] = {}
    for code, signal in first_day_signals.items():
        if signal["holding_status"] == "NOT_HELD":
            continue
        ind = first_day_market.get(code)
        if not ind:
            continue
        state = CodeState()
        state.is_held = True
        state.holding_days = signal["holding_days"]
        # pnl_pct 只有當天action=SELL時才會寫進log（generate_signal_by_rules()的
        # HOLD/BUY分支不回傳這個欄位），查不到就退回0.0（假設起點打平，用當天
        # 收盤價當均價），只影響起點當下的估計，不影響後續用真實指標算出的訊號。
        pnl_pct = signal.get("pnl_pct", 0.0)
        state.avg_cost = ind["close"] / (1 + pnl_pct) if (1 + pnl_pct) != 0 else ind["close"]
        states[code] = state
    return states


def _evaluate_day(
    ind: dict,
    state: CodeState,
    use_hysteresis: bool,
    use_min_holding: bool,
    is_large_decline_day: bool = False,
    use_cooldown: bool = False,
    use_position_tag: bool = False,
    use_bbands: bool = False,
    bbands_pct_b: float | None = None,
) -> dict:
    """套用一天的規則，回傳 {"action", "sell_type", "is_new_entry"} 並就地更新 state。"""

    pnl_pct = (ind["close"] - state.avg_cost) / state.avg_cost if state.is_held and state.avg_cost else 0.0

    if use_cooldown and state.cooldown_remaining > 0:
        state.cooldown_remaining -= 1

    # 超買鎖定狀態更新：不管今天最後動作是什麼，鎖定/解鎖每天都要重新判斷
    if use_hysteresis:
        if ind["K"] > ind["K_90_percentile"]:
            state.overbought_lockout = True
        elif ind["K"] < ind["K_90_percentile"] * (1 - OVERBOUGHT_REENTRY_BUFFER):
            state.overbought_lockout = False

    action, sell_type = HOLD, None
    was_held_before_today = state.is_held

    if state.is_held:
        state.holding_days += 1

        # breakout_seen 每天都要更新，不管技術性賣出閘門開不開（見上方邊界
        # 案例修正說明）——大跌日gate關閉那天如果股價正好站上通道，這個觀察
        # 還是要記下來，等gate重開才不會漏接後續的「跌回通道內」確認訊號。
        if use_bbands and bbands_pct_b is not None and bbands_pct_b > BB_OVERBOUGHT_PCT_B_THRESHOLD:
            state.breakout_seen = True

        if pnl_pct <= HARD_STOP_LOSS_FULL_TRIGGER_PCT:
            action, sell_type = SELL, HARD_STOP_LOSS
            state.is_held, state.avg_cost, state.holding_days = False, None, 0
            state.has_exited_before = True
        elif pnl_pct <= HARD_STOP_LOSS_PARTIAL_TRIGGER_PCT:
            action, sell_type = SELL, HARD_STOP_LOSS
        else:
            technical_sell_suppressed = (
                is_large_decline_day
                or (use_min_holding and state.holding_days < MIN_HOLDING_DAYS_BEFORE_TECHNICAL_SELL)
                or (use_cooldown and state.cooldown_remaining > 0)
            )
            if not technical_sell_suppressed:
                if use_bbands:
                    # 方案E：曾經站上過通道（breakout_seen持久化旗標）、現在
                    # 跌回通道內才算超買（見上方修正說明）
                    is_overbought = (
                        state.breakout_seen
                        and bbands_pct_b is not None
                        and bbands_pct_b <= BB_OVERBOUGHT_PCT_B_THRESHOLD
                    )
                else:
                    is_overbought = ind["K"] > ind["K_90_percentile"]
                death_cross_ratio = DEATH_CROSS_SELL_THRESHOLD_RATIO if use_hysteresis else 1.0
                ma_dead_cross = ind["MA20"] < ind["MA60"] * death_cross_ratio

                # 方案D：倉位標籤——已經是Half_Hold的部位，同一個超買理由不會
                # 再觸發一次賣出，直到部位重新變回Full（見_evaluate_day()下方
                # 「新進場」分支跟seed_initial_states()）。
                overbought_suppressed_by_tag = (
                    use_position_tag and state.position_tag == POSITION_TAG_HALF_HOLD
                )

                if is_overbought and not overbought_suppressed_by_tag:
                    action, sell_type = SELL, OVERBOUGHT
                    if use_cooldown:
                        state.cooldown_remaining = COOLDOWN_DAYS_AFTER_TECHNICAL_SELL
                    if use_position_tag:
                        state.position_tag = POSITION_TAG_HALF_HOLD
                    if use_bbands:
                        state.breakout_seen = False  # 訊號已消費
                elif ma_dead_cross:
                    action, sell_type = SELL, TREND_REVERSE
                    if use_cooldown:
                        state.cooldown_remaining = COOLDOWN_DAYS_AFTER_TECHNICAL_SELL
                    if use_position_tag:
                        # 邊界案例修正（2026-09-28，同步agents/strategist.py）：
                        # 趨勢反轉賣出（不管全賣還是賣一半）都要把標籤設成
                        # Half_Hold，防止部位剩一半時被超買規則誤判成全新
                        # Full部位再砍一次。
                        state.position_tag = POSITION_TAG_HALF_HOLD
                    if ind["K"] < ind["D"]:
                        state.is_held, state.avg_cost, state.holding_days = False, None, 0
                        state.has_exited_before = True

    is_new_entry, is_round_trip_reentry = False, False
    if action == HOLD:
        golden_cross_strong = ind["MA20"] > ind["MA60"] * MA_GOLDEN_CROSS_STRONG_RATIO
        bullish_momentum = ind["K"] > ind["D"]
        if use_bbands:
            not_overbought = bbands_pct_b is None or bbands_pct_b <= BB_OVERBOUGHT_PCT_B_THRESHOLD
        else:
            not_overbought = (
                (not state.overbought_lockout) if use_hysteresis else ind["K"] < ind["K_90_percentile"]
            )
        if golden_cross_strong and bullish_momentum and not_overbought:
            action = BUY
            if not state.is_held:
                is_new_entry = True
                is_round_trip_reentry = state.has_exited_before
                state.is_held, state.avg_cost, state.holding_days = True, ind["close"], 0
                state.position_tag = POSITION_TAG_FULL  # 新進場（含重新進場）重置成Full
                state.breakout_seen = False  # 新進場一併重置

    return {
        "action": action,
        "sell_type": sell_type,
        "is_new_entry": is_new_entry,
        "is_round_trip_reentry": is_round_trip_reentry,
    }


def replay(
    daily: dict,
    use_hysteresis: bool,
    use_min_holding: bool,
    use_cooldown: bool = False,
    use_position_tag: bool = False,
    use_bbands: bool = False,
    bbands_data: dict[str, dict[str, float]] | None = None,
) -> dict:
    """對所有出現過的股票、從9/14真實持股狀態開始逐日重放規則，統計「新進場」
    次數（NOT_HELD→BUY的轉換）跟 SELL 事件數。
    """

    states = seed_initial_states(daily)
    new_entry_count, sell_events, round_trip_count = 0, 0, 0
    sell_by_type: dict[str, int] = {HARD_STOP_LOSS: 0, OVERBOUGHT: 0, TREND_REVERSE: 0}
    bbands_data = bbands_data or {}

    for date in LOG_DATES:
        market_data = daily[date]["market_data"]
        is_large_decline_day = daily[date]["is_large_decline_day"]
        for code, ind in market_data.items():
            if code.startswith("_"):
                continue
            state = states.setdefault(code, CodeState())
            bbands_pct_b = bbands_data.get(code, {}).get(date)
            result = _evaluate_day(
                ind,
                state,
                use_hysteresis,
                use_min_holding,
                is_large_decline_day,
                use_cooldown,
                use_position_tag,
                use_bbands,
                bbands_pct_b,
            )
            if result["is_new_entry"]:
                new_entry_count += 1
                if result["is_round_trip_reentry"]:
                    round_trip_count += 1
            elif result["action"] == SELL:
                sell_events += 1
                sell_by_type[result["sell_type"]] += 1

    return {
        "new_entry": new_entry_count,
        "round_trip_reentry": round_trip_count,
        "sell": sell_events,
        "sell_by_type": sell_by_type,
    }


def real_baseline_from_logs() -> dict:
    """直接從真實 signal_analysis 統計 8 天實際的「新進場」跟 SELL 次數，當作
    跟重放結果對照的 sanity check（不是這次實驗要改動的對象）。
    """

    new_entry, sell = 0, 0
    sell_by_type: dict[str, int] = {}
    for date in LOG_DATES:
        path = LOGS_DIR / f"daily_log_{date}.json"
        with open(path, encoding="utf-8") as f:
            events = json.load(f)["events"]
        signal_analysis = next(
            e for e in events if e["type"] == "AGENT_EXECUTION" and e["agent"] == "strategist"
        )["output_summary"]["signal_analysis"]
        for signal in signal_analysis.values():
            if signal["action"] == BUY and signal["holding_status"] == "NOT_HELD":
                new_entry += 1
            elif signal["action"] == SELL:
                sell += 1
                sell_by_type[signal["sell_type"]] = sell_by_type.get(signal["sell_type"], 0) + 1
    return {"new_entry": new_entry, "sell": sell, "sell_by_type": sell_by_type}


def main() -> None:
    daily = load_daily_logs()

    real = real_baseline_from_logs()
    print("真實8天log裡的實際數字（sanity check，不是本次實驗要改動的對象）：")
    print(f"  新進場 {real['new_entry']} 次、SELL {real['sell']} 次，SELL細分：{real['sell_by_type']}\n")

    all_codes = sorted({code for d in daily.values() for code in d["market_data"] if not code.startswith("_")})
    print(f"抓 {len(all_codes)} 檔股票的真實歷史收盤價，算20日布林通道%B...")
    bbands_data = fetch_bbands_pct_b(all_codes)
    print(f"成功取得布林通道資料的股票數：{len(bbands_data)}\n")

    baseline = replay(daily, use_hysteresis=False, use_min_holding=False)
    c_only = replay(daily, use_hysteresis=False, use_min_holding=False, use_cooldown=True)
    d_only = replay(daily, use_hysteresis=False, use_min_holding=False, use_position_tag=True)
    e_only = replay(daily, use_hysteresis=False, use_min_holding=False, use_bbands=True, bbands_data=bbands_data)
    de = replay(
        daily, use_hysteresis=False, use_min_holding=False,
        use_position_tag=True, use_bbands=True, bbands_data=bbands_data,
    )
    bde = replay(
        daily, use_hysteresis=False, use_min_holding=True,
        use_position_tag=True, use_bbands=True, bbands_data=bbands_data,
    )

    print("=== 重放（各版本共用9/14真實持股起點+8天真實K/D/MA/90分位資料）===\n")
    print(f"{'版本':<20}{'新進場':<8}{'其中round trip':<16}{'SELL':<8}{'SELL(硬停損)':<14}{'SELL(超買)':<12}{'SELL(趨勢反轉)':<14}")
    rows = [
        ("現狀規則", baseline),
        ("C(出場冷卻期)", c_only),
        ("D(倉位標籤)", d_only),
        ("E(布林通道%B)", e_only),
        ("D+E", de),
        ("B+D+E", bde),
    ]
    for name, result in rows:
        s = result["sell_by_type"]
        print(
            f"{name:<20}{result['new_entry']:<8}{result['round_trip_reentry']:<16}{result['sell']:<8}"
            f"{s[HARD_STOP_LOSS]:<14}{s[OVERBOUGHT]:<12}{s[TREND_REVERSE]:<14}"
        )

    print(f"\n現狀規則 SELL {baseline['sell']} 次")
    for name, result in rows[1:]:
        print(f"{name}：{result['sell']} 次（-{baseline['sell']-result['sell']}，"
              f"超買賣出 {baseline['sell_by_type'][OVERBOUGHT]}→{result['sell_by_type'][OVERBOUGHT]}）")

    print(
        "\nC vs D 的差異：C是固定天數冷卻（賣過就等3天，不管部位是不是還是超買），"
        "D是狀態機（賣過一次就鎖住，直到全部出清重新進場才解鎖，不看天數）——"
        "理論上D比C更精確，因為C如果冷卻期一過、股票還在超買，會再觸發一次；"
        "D只要沒出清就不會再觸發第二次，數字上兩者的差異可以直接看上面C跟D兩列。"
    )


if __name__ == "__main__":
    main()
