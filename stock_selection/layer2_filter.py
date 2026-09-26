"""
第二層篩選 - 多因子打分邏輯

對應 my_doc/stock_selection_strategy.md 第二層：動能技術(40%)、法人籌碼(30%)、
營運動能加速度(30%)，總分100分由高到低排序。跟 layer1_filter.py 一樣是純
函數，輸入原始資料、輸出「分數 + 逐步驟明細」，缺資料一律算0分並附上原因，
不是假裝有分數（比照第一層「查無資料一律不通過」的既定政策）。
"""

MOMENTUM_BASE_SCORE = 20  # 基礎門檻（股價>60MA 且 20天報酬>0，兩個都過才給）
MOMENTUM_VOLUME_BONUS_SCORE = 20  # 攻擊量加分（5日均量比 > VOLUME_RATIO_THRESHOLD）
VOLUME_RATIO_THRESHOLD = 1.2

TRUST_BUY_DAYS_HIGH_THRESHOLD = 3  # 投信近5日連買天數 >= 此值 得高分
TRUST_BUY_DAYS_HIGH_SCORE = 15
TRUST_BUY_DAYS_LOW_SCORE = 5  # 連買 1~2 天

FOREIGN_TRUST_RATIO_HIGH_THRESHOLD = 0.10  # 外資+投信買超佔成交量比重 >= 此值 得高分
FOREIGN_TRUST_RATIO_HIGH_SCORE = 15
FOREIGN_TRUST_RATIO_MID_THRESHOLD = 0.05  # 5% ~ 9.9%
FOREIGN_TRUST_RATIO_MID_SCORE = 5

REVENUE_ACCELERATION_SCORE = 30  # 當月YoY - 上月YoY > 0 才給滿分
# 加速度沒有轉強（<=0%），但當月YoY本身還在高檔（10%~29%），代表營收沒有
# 「加速」，但底子還沒轉壞，給一半分數，不是直接0分。
REVENUE_ACCELERATION_STILL_STRONG_SCORE = 15
REVENUE_ACCELERATION_STILL_STRONG_YOY_MIN = 10.0
REVENUE_ACCELERATION_STILL_STRONG_YOY_MAX = 29.0

# 每個因子「滿分」是多少，算 score_pct（見 compute_layer2_score）要用——某項
# 因子資料不足時，不能算它0分還硬算進分母，那樣等於變相認定「資料不足=一定
# 不合格」；改成該項不計入滿分，用「在能測量的項目裡拿了多少比例」來比較。
MOMENTUM_MAX_SCORE = MOMENTUM_BASE_SCORE + MOMENTUM_VOLUME_BONUS_SCORE
INSTITUTIONAL_MAX_SCORE = TRUST_BUY_DAYS_HIGH_SCORE + FOREIGN_TRUST_RATIO_HIGH_SCORE
REVENUE_ACCELERATION_MAX_SCORE = REVENUE_ACCELERATION_SCORE

MA60_WINDOW = 60
RETURN_20D_WINDOW = 20
VOLUME_RATIO_BASELINE_DAYS = 5


def calculate_ma60(daily_history: list[dict]) -> float | None:
    """60日均線（季線）。daily_history 是由舊到新排序的 [{"close": ...}, ...]。"""

    closes = [day["close"] for day in daily_history[-MA60_WINDOW:]]
    if len(closes) < MA60_WINDOW:
        return None
    return sum(closes) / len(closes)


def calculate_return_20d_pct(daily_history: list[dict]) -> float | None:
    """近20天累積報酬率（%）：今天收盤價相對20個交易日前收盤價的漲跌幅。"""

    if len(daily_history) < RETURN_20D_WINDOW + 1:
        return None
    past_close = daily_history[-(RETURN_20D_WINDOW + 1)]["close"]
    latest_close = daily_history[-1]["close"]
    if past_close == 0:
        return None
    return (latest_close - past_close) / past_close * 100


def calculate_volume_ratio_5d(daily_history: list[dict]) -> float | None:
    """成交量ratio：今日成交量 ÷ 前5個交易日（不含今天）的平均成交量。"""

    if len(daily_history) < VOLUME_RATIO_BASELINE_DAYS + 1:
        return None
    latest_volume = daily_history[-1]["shares_traded"]
    baseline_days = daily_history[-(VOLUME_RATIO_BASELINE_DAYS + 1):-1]
    baseline_avg = sum(day["shares_traded"] for day in baseline_days) / len(baseline_days)
    if baseline_avg == 0:
        return None
    return latest_volume / baseline_avg


def score_momentum_factor(
    latest_close: float | None,
    ma60: float | None,
    return_20d_pct: float | None,
    volume_ratio_5d: float | None,
) -> dict:
    """40% 動能技術因子。

    基礎門檻（股價>60MA 且 近20天累積報酬>0%）兩項要同時滿足才有20分；只要
    有一項沒過，整個40分（含量能加分）都是0分，不是只扣基礎分——規格原文
    「不符基礎門檻則整項0分」講的是整個40分的「項」，不是20分的子項。
    """

    if latest_close is None or ma60 is None or return_20d_pct is None:
        return {"score": 0, "base_passed": False, "volume_bonus": False, "reason": "股價/季線/20天報酬資料不足"}

    above_ma60 = latest_close > ma60
    positive_return = return_20d_pct > 0
    base_passed = above_ma60 and positive_return

    if not base_passed:
        return {
            "score": 0,
            "base_passed": False,
            "volume_bonus": False,
            "above_ma60": above_ma60,
            "return_20d_pct": round(return_20d_pct, 2),
        }

    volume_bonus = volume_ratio_5d is not None and volume_ratio_5d > VOLUME_RATIO_THRESHOLD
    score = MOMENTUM_BASE_SCORE + (MOMENTUM_VOLUME_BONUS_SCORE if volume_bonus else 0)
    return {
        "score": score,
        "base_passed": True,
        "volume_bonus": volume_bonus,
        "above_ma60": above_ma60,
        "return_20d_pct": round(return_20d_pct, 2),
        "volume_ratio_5d": round(volume_ratio_5d, 2) if volume_ratio_5d is not None else None,
    }


def score_institutional_factor(trust_buy_days_5d: int | None, foreign_trust_net_buy_ratio: float | None) -> dict:
    """30% 法人籌碼因子（投信連買天數15分 + 外資投信買超佔比15分）。

    上櫃股的近5日法人資料要靠每天實際跑一次逐日累積（TPEx這支API沒有歷史
    查詢），沒累積夠5天時這裡直接算0分並附上原因，不是誤判。
    """

    if trust_buy_days_5d is None or foreign_trust_net_buy_ratio is None:
        return {
            "score": 0,
            "days_score": 0,
            "ratio_score": 0,
            "reason": "法人買賣超資料不足（可能是上櫃股近5日歷史還沒累積夠）",
        }

    if trust_buy_days_5d >= TRUST_BUY_DAYS_HIGH_THRESHOLD:
        days_score = TRUST_BUY_DAYS_HIGH_SCORE
    elif trust_buy_days_5d >= 1:
        days_score = TRUST_BUY_DAYS_LOW_SCORE
    else:
        days_score = 0

    if foreign_trust_net_buy_ratio >= FOREIGN_TRUST_RATIO_HIGH_THRESHOLD:
        ratio_score = FOREIGN_TRUST_RATIO_HIGH_SCORE
    elif foreign_trust_net_buy_ratio >= FOREIGN_TRUST_RATIO_MID_THRESHOLD:
        ratio_score = FOREIGN_TRUST_RATIO_MID_SCORE
    else:
        ratio_score = 0

    return {
        "score": days_score + ratio_score,
        "days_score": days_score,
        "ratio_score": ratio_score,
        "trust_buy_days_5d": trust_buy_days_5d,
        "foreign_trust_net_buy_ratio": round(foreign_trust_net_buy_ratio, 4),
    }


def score_revenue_acceleration_factor(current_month_yoy_pct: float | None, last_month_yoy_pct: float | None) -> dict:
    """30% 營運動能加速度：
    - 當月營收YoY − 上月營收YoY > 0（加速）→ 滿分30
    - 沒加速（<=0%），但當月YoY本身還在10%~29%這個高檔區間 → 15分（底子還沒轉壞）
    - 其他情況 → 0分
    """

    if current_month_yoy_pct is None or last_month_yoy_pct is None:
        return {"score": 0, "reason": "缺當月或上月營收YoY資料"}

    acceleration_pct = current_month_yoy_pct - last_month_yoy_pct

    if acceleration_pct > 0:
        score = REVENUE_ACCELERATION_SCORE
    elif REVENUE_ACCELERATION_STILL_STRONG_YOY_MIN <= current_month_yoy_pct <= REVENUE_ACCELERATION_STILL_STRONG_YOY_MAX:
        score = REVENUE_ACCELERATION_STILL_STRONG_SCORE
    else:
        score = 0

    return {"score": score, "acceleration_pct": round(acceleration_pct, 2)}


def compute_layer2_score(
    stock: dict,
    latest_close: float | None,
    ma60: float | None,
    return_20d_pct: float | None,
    volume_ratio_5d: float | None,
    trust_buy_days_5d: int | None,
    foreign_trust_net_buy_ratio: float | None,
    trust_net_buy_shares_5d: float | None,
    current_month_yoy_pct: float | None,
    last_month_yoy_pct: float | None,
) -> dict:
    """把一支股票的原始資料套上三因子，回傳逐因子明細 + 總分 + 得分比例。

    某項因子資料不足時（該因子的 dict 裡有 "reason" 這個key，見三個
    score_*_factor() 函式），這項不計入 max_possible_score——排序主要依據是
    score_pct（在「能測量的項目」裡拿了多少比例），不是直接比 total_score，
    不然資料不足的項目形同被扣分，變相懲罰資料本來就比較難拿到的股票（目前
    主要是上櫃股的法人籌碼因子，見 data_sources.py 對應的說明）。
    """

    momentum = score_momentum_factor(latest_close, ma60, return_20d_pct, volume_ratio_5d)
    institutional = score_institutional_factor(trust_buy_days_5d, foreign_trust_net_buy_ratio)
    revenue_acceleration = score_revenue_acceleration_factor(current_month_yoy_pct, last_month_yoy_pct)

    total_score = momentum["score"] + institutional["score"] + revenue_acceleration["score"]

    max_possible_score = (
        (0 if "reason" in momentum else MOMENTUM_MAX_SCORE)
        + (0 if "reason" in institutional else INSTITUTIONAL_MAX_SCORE)
        + (0 if "reason" in revenue_acceleration else REVENUE_ACCELERATION_MAX_SCORE)
    )
    score_pct = round(total_score / max_possible_score * 100, 2) if max_possible_score > 0 else 0.0

    return {
        "code": stock["code"],
        "name": stock["name"],
        "market_type": stock["market_type"],
        "sector_main": stock.get("sector_main", ""),
        "total_score": total_score,
        "max_possible_score": max_possible_score,
        "score_pct": score_pct,
        "momentum": momentum,
        "institutional": institutional,
        "revenue_acceleration": revenue_acceleration,
        # 同分遞補排序用的原始值，跟三因子的計分明細分開存，sort_key() 不用去挖
        # 巢狀 dict 裡不一定存在的欄位。
        "tiebreak_current_month_yoy_pct": current_month_yoy_pct,
        "tiebreak_trust_net_buy_shares_5d": trust_net_buy_shares_5d,
        "tiebreak_return_20d_pct": return_20d_pct,
    }


def sort_key(result: dict) -> tuple:
    """得分比例（score_pct）由高到低；同分時依規格的三層遞補規則：
    ① 最新單月營收YoY絕對值較高者優先
    ② 投信近5日累積買超張數較多者優先
    ③ 近20天累積報酬率較低（基期相對安全）者優先

    用 score_pct 排序不是 total_score，理由見 compute_layer2_score() 的說明。
    缺值一律當作該項「最不利」處理，不能讓 None 讓排序報錯，也不能讓缺資料的
    股票因為 None 被誤判排到最前面。
    """

    yoy = result["tiebreak_current_month_yoy_pct"]
    trust_shares = result["tiebreak_trust_net_buy_shares_5d"]
    return_20d = result["tiebreak_return_20d_pct"]

    return (
        -result["score_pct"],
        -abs(yoy) if yoy is not None else 0.0,
        -trust_shares if trust_shares is not None else 0.0,
        return_20d if return_20d is not None else float("inf"),
    )
