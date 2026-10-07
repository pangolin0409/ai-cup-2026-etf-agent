"""
第二層篩選 - 多因子打分邏輯

對應 my_doc/stock_selection_strategy.md 第二層：動能技術(40%)、法人籌碼(30%)、
營運動能加速度(30%)，總分100分由高到低排序。跟 layer1_filter.py 一樣是純
函數，輸入原始資料、輸出「分數 + 逐步驟明細」，缺資料一律算0分並附上原因，
不是假裝有分數（比照第一層「查無資料一律不通過」的既定政策）。
"""

# 【2026-09-28 改版】原本動能因子是「60MA+20天報酬 AND門檻（20分）+ 量能二元
# 加分（20分）」，過門檻才給量能分，回測發現這個AND邏輯反而拖累表現：
# - 用n=6歷史回測，價格動能（60MA+20天報酬）單獨測是負向訊號（平均百分位僅
#   32-34%，低於50%隨機基準），量能比單獨測表現很好（67.2%）；但n=15補測後，
#   價格動能單獨測其實也有62-63%水準，跟n=6的結論矛盾——n=6的「價格動能沒用」
#   是小樣本雜訊，不是真的。
# - 但即使價格動能單獨測不差，「兩者都保留、都連續分級」的v2版本（20天報酬
#   20分+量能比20分相加）在n=15綜合測試反而比「純量能」的v1版本差（v1贏0050
#   12/15 vs v2只有9/15）——代表兩個訊號混合計分有負面交互作用，不是簡單相加
#   更好。v1（純量能連續分級）在n=6、n=15兩次測試都是表現最穩定、最好的版本，
#   所以採用v1：動能因子只看5日均量比，不看價格（60MA、20天報酬），也不用
#   AND門檻鎖住。20天報酬還是保留在 compute_layer2_score() 的同分遞補依據裡
#   （見 sort_key()），只是不再影響動能因子本身的分數。
#
# 連續分級（不是原本二元的0/20），讓量能比自己的區分度能發揮出來——原本
# 二元門檻太粗糙，很多股票會卡在同一個分數，見對話紀錄「權重搜索」那次的
# 發現（法人籌碼/營收因子太粗糙，容易打結，量能比不該重蹈覆轍）。
VOLUME_RATIO_TIER_2_THRESHOLD = 2.0  # ratio > 此值 得滿分40
VOLUME_RATIO_TIER_2_SCORE = 40
VOLUME_RATIO_TIER_1_THRESHOLD = 1.6  # 1.6 < ratio <= 2.0 得30分
VOLUME_RATIO_TIER_1_SCORE = 30
VOLUME_RATIO_TIER_0_THRESHOLD = 1.2  # 1.2 < ratio <= 1.6 得20分
VOLUME_RATIO_TIER_0_SCORE = 20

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
MOMENTUM_MAX_SCORE = VOLUME_RATIO_TIER_2_SCORE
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


def score_momentum_factor(volume_ratio_5d: float | None) -> dict:
    """40% 動能技術因子（2026-09-28改版，只看5日均量比，連續分級）。

    原本還看「股價>60MA 且 20天報酬>0」這組AND門檻，回測證實這組門檻混進來
    計分反而拖累表現（見上方 VOLUME_RATIO_TIER_* 常數的說明），改版後動能
    因子完全只看量能比，不看價格本身——20天報酬還是有算，只是移到
    compute_layer2_score() 的同分遞補依據，不影響這裡的分數。
    """

    if volume_ratio_5d is None:
        return {"score": 0, "reason": "5日均量比資料不足"}

    if volume_ratio_5d > VOLUME_RATIO_TIER_2_THRESHOLD:
        score = VOLUME_RATIO_TIER_2_SCORE
    elif volume_ratio_5d > VOLUME_RATIO_TIER_1_THRESHOLD:
        score = VOLUME_RATIO_TIER_1_SCORE
    elif volume_ratio_5d > VOLUME_RATIO_TIER_0_THRESHOLD:
        score = VOLUME_RATIO_TIER_0_SCORE
    else:
        score = 0

    return {"score": score, "volume_ratio_5d": round(volume_ratio_5d, 2)}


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
    volume_ratio_5d: float | None,
    trust_buy_days_5d: int | None,
    foreign_trust_net_buy_ratio: float | None,
    trust_net_buy_shares_5d: float | None,
    current_month_yoy_pct: float | None,
    last_month_yoy_pct: float | None,
    return_20d_pct: float | None = None,
) -> dict:
    """把一支股票的原始資料套上三因子，回傳逐因子明細 + 總分 + 得分比例。

    某項因子資料不足時（該因子的 dict 裡有 "reason" 這個key，見三個
    score_*_factor() 函式），這項不計入 max_possible_score——排序主要依據是
    score_pct（在「能測量的項目」裡拿了多少比例），不是直接比 total_score，
    不然資料不足的項目形同被扣分，變相懲罰資料本來就比較難拿到的股票（目前
    主要是上櫃股的法人籌碼因子，見 data_sources.py 對應的說明）。

    return_20d_pct（選填）：2026-09-28改版後不影響動能因子分數（見
    score_momentum_factor()），只用在 sort_key() 的同分遞補規則③，這裡
    單純存起來供排序用，不參與 total_score/max_possible_score 計算。
    """

    momentum = score_momentum_factor(volume_ratio_5d)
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
