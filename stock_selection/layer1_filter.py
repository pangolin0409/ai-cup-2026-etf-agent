"""
第一層篩選 - 判斷邏輯

第一層的 6 個條件（規則見 docs/context/stock_selection.md）。每個條件各自一個
純函數，輸入原始資料、輸出「實際數值 + 有沒有通過」，不是只回傳布林值——
這樣看得出「差在哪裡沒過」，不是黑箱判斷。缺資料一律視為不通過（保守處理，
不是預設放行），並在結果裡註明原因，跟「有查到資料但真的不合格」分開看。
"""

LOT_SIZE = 1000  # 1張 = 1000股（跟 config/settings.py 的 SHARES_PER_LOT 同一個概念）

VOLUME_MIN_LOTS_NORMAL = 1000  # 日成交量門檻：一般股票 > 1000張
VOLUME_MIN_LOTS_HIGH_PRICE = 300  # 股價 > HIGH_PRICE_THRESHOLD 時，門檻降為 > 300張
HIGH_PRICE_THRESHOLD = 500.0

TRAILING_EPS_QUARTERS = 4  # 近4季累計EPS

MAX_CONSECUTIVE_LOSS_QUARTERS = 3  # 連續虧損達此季數（含）就不合格，即最多容許連虧2季

MARGIN_TO_MARKET_CAP_MAX_RATIO = 0.05  # 融資餘額(換算成金額) / 市值 上限

# 月營收YoY判斷依產業別分三種待遇：
# 1. 豁免：本業不是「賣貨」的營收模式（金控子公司合併認列、生技公司常在
#    藥證審核期沒有穩定營收），單月營收YoY對這些產業沒有代表性，直接跳過。
# 2. 改用累計營收YoY：傳產/景氣循環股（水泥、鋼鐵、塑化、航運等）單月營收
#    受淡旺季/接單時點影響波動大，累計數比較能反映真實趨勢。
# 3. 其餘維持原本最嚴格的單月營收YoY判斷。
REVENUE_YOY_EXEMPT_SECTORS = {"金融保險", "生技醫療"}
REVENUE_YOY_CUMULATIVE_SECTORS = {
    "水泥工業",
    "鋼鐵工業",
    "塑膠工業",
    "塑料工業",
    "化學工業",
    "電機機械",
    "航運業",
    "汽車工業",
    "貿易百貨",
    "食品工業",
    "通信網路業",
}

# 台股現股每日漲跌幅限制 ±10%，跌停抓 -9.9% 留一點容差，避免因為四捨五入
# 剛好卡在 -9.98%、-9.99% 這種實際上已經跌停的邊界被漏掉。
LIMIT_DOWN_THRESHOLD_PCT = -0.099


def check_volume(latest_shares_traded: float | None, latest_close: float | None) -> dict:
    """日成交量 > 1000張（股價 > 500元時降為 > 300張）。"""

    if latest_shares_traded is None or latest_close is None:
        return {"value": None, "threshold": None, "passed": False, "reason": "查無近期成交量/收盤價資料"}

    lots = latest_shares_traded / LOT_SIZE
    threshold = VOLUME_MIN_LOTS_HIGH_PRICE if latest_close > HIGH_PRICE_THRESHOLD else VOLUME_MIN_LOTS_NORMAL
    return {"value": round(lots, 1), "threshold": threshold, "passed": lots > threshold}


def check_eps_trailing_4q(quarterly_eps: list[float | None]) -> dict:
    """近4季累計EPS > 0。quarterly_eps 由新到舊排序，任何一季缺值就視為資料不足。"""

    trailing = quarterly_eps[:TRAILING_EPS_QUARTERS]
    if len(trailing) < TRAILING_EPS_QUARTERS or any(v is None for v in trailing):
        return {"value": None, "passed": False, "reason": "近4季EPS資料不足"}

    total = sum(trailing)
    return {"value": round(total, 2), "passed": total > 0}


def check_revenue_yoy(sector_main: str, single_month_yoy_pct: float | None, cumulative_yoy_pct: float | None) -> dict:
    """最新單月營收 YoY > 0%，依產業別改用不同基準（見上面三個常數的說明）。"""

    if sector_main in REVENUE_YOY_EXEMPT_SECTORS:
        return {"value": None, "passed": True, "basis": "exempt", "reason": f"{sector_main}豁免月營收YoY檢查"}

    if sector_main in REVENUE_YOY_CUMULATIVE_SECTORS:
        if cumulative_yoy_pct is None:
            return {"value": None, "passed": False, "basis": "cumulative", "reason": "查無累計營收YoY資料"}
        return {"value": round(cumulative_yoy_pct, 2), "passed": cumulative_yoy_pct > 0, "basis": "cumulative"}

    if single_month_yoy_pct is None:
        return {"value": None, "passed": False, "basis": "single_month", "reason": "查無月營收資料"}
    return {"value": round(single_month_yoy_pct, 2), "passed": single_month_yoy_pct > 0, "basis": "single_month"}


def check_margin_to_market_cap(margin_balance_lots: float | None, latest_close: float | None, market_cap: float | None) -> dict:
    """融資餘額 / 市值 ≤ 5%（MARGIN_TO_MARKET_CAP_MAX_RATIO）。融資餘額原始單位是「張」，要換算成金額
    （張數 × 1000股 × 股價）才能跟市值比。
    """

    if margin_balance_lots is None or latest_close is None or not market_cap:
        return {"value": None, "passed": False, "reason": "融資餘額/股價/市值資料不足"}

    margin_value = margin_balance_lots * LOT_SIZE * latest_close
    ratio = margin_value / market_cap
    return {"value": round(ratio, 4), "passed": ratio <= MARGIN_TO_MARKET_CAP_MAX_RATIO}


def check_no_consecutive_losses(quarterly_eps: list[float | None]) -> dict:
    """未連續虧損3季以上（最長連續EPS<0的季數要 < 3）。

    quarterly_eps 由新到舊排序。缺值（None）視為序列中斷，不會讓中斷前後的
    虧損季數被誤接成同一段連續虧損。
    """

    max_streak = 0
    current_streak = 0
    for value in quarterly_eps:
        if value is None:
            current_streak = 0
            continue
        if value < 0:
            current_streak += 1
            max_streak = max(max_streak, current_streak)
        else:
            current_streak = 0

    return {"value": max_streak, "passed": max_streak < MAX_CONSECUTIVE_LOSS_QUARTERS}


def check_no_limit_down(daily_history: list[dict]) -> dict:
    """最近10日無跌停。daily_history 是由舊到新排序的 [{"close": ...}, ...]。"""

    if len(daily_history) < 2:
        return {"value": None, "passed": False, "reason": "近期收盤價資料不足"}

    hit_limit_down = False
    for previous_day, current_day in zip(daily_history, daily_history[1:]):
        if previous_day["close"] <= 0:
            continue
        change_pct = (current_day["close"] - previous_day["close"]) / previous_day["close"]
        if change_pct <= LIMIT_DOWN_THRESHOLD_PCT:
            hit_limit_down = True
            break

    return {"value": hit_limit_down, "passed": not hit_limit_down}


def evaluate_layer1(
    stock: dict,
    monthly_revenue: dict | None,
    margin_balance_lots: float | None,
    daily_history: list[dict],
    fundamentals: dict,
) -> dict:
    """把一支股票的原始資料套上 6 個條件，回傳逐條件明細 + 是否全部通過。"""

    latest_close = daily_history[-1]["close"] if daily_history else None
    latest_shares_traded = daily_history[-1]["shares_traded"] if daily_history else None
    quarterly_eps = fundamentals.get("quarterly_eps", [])

    checks = {
        "volume": check_volume(latest_shares_traded, latest_close),
        "eps_trailing_4q": check_eps_trailing_4q(quarterly_eps),
        "revenue_yoy": check_revenue_yoy(
            stock.get("sector_main", ""),
            monthly_revenue.get("yoy_pct") if monthly_revenue else None,
            monthly_revenue.get("cumulative_yoy_pct") if monthly_revenue else None,
        ),
        "margin_to_market_cap": check_margin_to_market_cap(
            margin_balance_lots, latest_close, fundamentals.get("market_cap")
        ),
        "no_consecutive_losses": check_no_consecutive_losses(quarterly_eps),
        "no_limit_down": check_no_limit_down(daily_history),
    }

    return {
        "code": stock["code"],
        "name": stock["name"],
        "market_type": stock["market_type"],
        "sector_main": stock.get("sector_main", ""),
        "passed": all(check["passed"] for check in checks.values()),
        "checks": checks,
    }
