"""
官方硬規則的判斷函數：持股檔數、單股上限、現金比例。

不做什麼：不產生反饋、不改權重（Compliance Checker 負責）。
上游：Compliance Checker（每輪檢查）、D-Plan 驗證（送出前獨立覆核）。
"""

from config import settings


def check_stock_count(allocation_plan: dict) -> dict:
    """檢查 1️⃣：持股檔數 20-30。"""

    held_codes = [code for code, item in allocation_plan.items() if item["target_shares"] > 0]
    count = len(held_codes)
    if count < settings.SELECTOR_TARGET_MIN:
        return {
            "required": f"{settings.SELECTOR_TARGET_MIN}-{settings.SELECTOR_TARGET_MAX}",
            "actual": count,
            "status": "FAIL",
            "message": f"只有 {count} 檔，需要 >= {settings.SELECTOR_TARGET_MIN}",
        }
    if count > settings.SELECTOR_TARGET_MAX:
        return {
            "required": f"{settings.SELECTOR_TARGET_MIN}-{settings.SELECTOR_TARGET_MAX}",
            "actual": count,
            "status": "FAIL",
            "message": f"有 {count} 檔，需要 <= {settings.SELECTOR_TARGET_MAX}",
        }
    return {
        "required": f"{settings.SELECTOR_TARGET_MIN}-{settings.SELECTOR_TARGET_MAX}",
        "actual": count,
        "status": "PASS",
    }


def check_single_stock_limit(allocation_plan: dict) -> dict:
    """檢查 2️⃣：單支占比上限（2330 <= 25%，其他 <= 10%）。"""

    tsmc_ratio = allocation_plan.get(settings.TSMC_STOCK_CODE, {}).get("final_allocation", 0.0)
    other_ratios = {
        code: item["final_allocation"]
        for code, item in allocation_plan.items()
        if code != settings.TSMC_STOCK_CODE
    }
    max_other_code = max(other_ratios, key=other_ratios.get) if other_ratios else None
    max_other_ratio = other_ratios.get(max_other_code, 0.0)

    tolerance = settings.ROUNDING_TOLERANCE
    tsmc_ok = tsmc_ratio <= settings.TSMC_ALLOCATION_LIMIT + tolerance
    other_ok = max_other_ratio <= settings.OTHER_STOCK_ALLOCATION_LIMIT + tolerance

    result = {
        "2330_limit": settings.TSMC_ALLOCATION_LIMIT,
        "2330_actual": round(tsmc_ratio, 4),
        "other_limit": settings.OTHER_STOCK_ALLOCATION_LIMIT,
        "max_other": round(max_other_ratio, 4),
        "max_other_code": max_other_code,
        "status": "PASS" if (tsmc_ok and other_ok) else "FAIL",
    }
    return result


def check_cash_ratio(cash_ratio: float) -> dict:
    """檢查 3️⃣：現金比例 < 25%（官方唯一硬規則，沒有官方下限，見 settings.CASH_RATIO_MAX）。"""

    tolerance = settings.ROUNDING_TOLERANCE
    required = f"< {settings.CASH_RATIO_MAX:.0%}"
    if cash_ratio < 0:
        return {"required": required, "actual": round(cash_ratio, 4), "status": "CRITICAL",
                "message": "現金為負，取消資格風險"}
    if cash_ratio > settings.CASH_RATIO_MAX + tolerance:
        return {"required": required, "actual": round(cash_ratio, 4), "status": "FAIL",
                "message": f"現金 {cash_ratio:.1%} 超過 {settings.CASH_RATIO_MAX:.0%} 上限"}
    return {"required": required, "actual": round(cash_ratio, 4), "status": "PASS"}
