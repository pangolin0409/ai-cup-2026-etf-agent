"""
主動型 ETF 前 N 大持股的衍生指標（擁擠度）。

不做什麼：不抓資料（update_active_etf_holdings.py）、不算 Active Share（Compliance）。
上游：D-Plan 觀察事實。
"""

from config import settings


def calculate_crowdedness(code: str, active_etf_holdings: dict) -> dict:
    """這檔股票在幾檔主動型 ETF 前N大出現過、平均權重多少（Active Share 的
    預防性提示，不是精確驗證）。

    跟 Compliance Checker 的 check_active_share() 用同一份
    data/active_etf_holdings.json，但目的不同：這裡只是選股/裁切
    當下的粗略提示（還沒有配置權重，算不出真正的 Active Share），真正精確
    的數字要等 Allocator 配完權重後才能驗證。
    """

    etf_count = 0
    weight_sum = 0.0
    for etf_top_n in active_etf_holdings.values():
        weight = etf_top_n.get(code)
        if weight is not None:
            etf_count += 1
            weight_sum += weight

    total_etfs = len(active_etf_holdings)
    etf_ratio = etf_count / total_etfs if total_etfs else 0.0
    return {
        "etf_count": etf_count,
        "etf_ratio": round(etf_ratio, 2),
        "average_weight": round(weight_sum / etf_count, 4) if etf_count else 0.0,
        "is_crowded": etf_ratio >= settings.ACTIVE_ETF_CROWDEDNESS_HIGH_RATIO,
    }
