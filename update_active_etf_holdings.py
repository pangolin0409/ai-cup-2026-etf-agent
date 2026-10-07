"""
更新主動型ETF持股資料（Active Share合規檢查用，見 config/settings.py 的
ACTIVE_SHARE_MINIMUM_RATIO 說明）。

背景：原本 data/active_etf_top10_holdings.json 是 2026-09-19 從
etfcompass.ai、Yahoo Finance 人工抓的一次性快照，沒有自動更新機制，而且
每檔ETF只抓了前10大持股——2026-10-07官方把比較範圍從前10大改成前15大後，
這份舊資料不夠用了。

資料來源：wantgoo.com的ETF成分股API
（https://www.wantgoo.com/stock/etf/{ETF代號}/all-constituent-combine-data），
回傳這檔ETF當前的完整持股清單（不是只有前N大），這裡只取前
settings.ACTIVE_ETF_HOLDINGS_TOP_N 檔。這個端點對預設的requests
User-Agent會擋（回傳空結果，不是400/403，容易被誤判成「資料本來就是空的」），
一般瀏覽器開得到——偽造桌面瀏覽器的User-Agent/Referer是常見的做法，不是在
繞過登入或付費牆，跟這整個專案其他抓取（TWSE、MOPS）性質一樣，都是公開
可查詢的市場資料。

用法：
    python3 update_active_etf_holdings.py          # 獨立執行，更新所有ETF
main.py 每天執行時也會自動呼叫 update_active_etf_holdings()，失敗時（網路
問題、網站改版）會印警告並沿用舊資料，不會讓當天的pipeline整個掛掉。
"""

import json
import time
from datetime import date

import requests

from config import settings

REQUEST_INTERVAL_SECONDS = 1.0  # 連續打30檔ETF容易被判定成自動化流量，每檔之間留點間隔

WANTGOO_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/129.0.0.0 Safari/537.36"
    ),
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.wantgoo.com/stock/etf/",
}


def fetch_etf_holdings(etf_code: str, top_n: int) -> dict[str, float]:
    """回傳 {股票代碼: 權重小數(0-1)}，取該ETF目前持股，按seq排序後取前top_n檔。"""

    url = f"https://www.wantgoo.com/stock/etf/{etf_code.lower()}/all-constituent-combine-data"
    response = requests.get(url, headers=WANTGOO_HEADERS, timeout=15)
    response.raise_for_status()
    data = response.json()

    ranked_holdings = sorted(data["stockHoldings"], key=lambda h: h["seq"])[:top_n]
    return {h["stockCode"]: round(h["weight"] / 100, 4) for h in ranked_holdings}


def update_active_etf_holdings(top_n: int = settings.ACTIVE_ETF_HOLDINGS_TOP_N) -> dict:
    """重新抓現有清單裡每一檔主動型ETF的前top_n大持股，寫回
    settings.ACTIVE_ETF_HOLDINGS_PATH。

    沿用現有檔案裡已經有的ETF代號清單（不會自動發現新上市的主動型ETF，
    清單本身要人工維護）——這支程式只負責「重新抓持股內容」，不負責「決定
    要追蹤哪些ETF」。單檔抓取失敗時沿用那一檔的舊資料，不中斷整批更新。
    """

    existing = json.loads(settings.ACTIVE_ETF_HOLDINGS_PATH.read_text(encoding="utf-8"))
    etf_codes = sorted(existing["etfs"].keys())

    updated_etfs = {}
    failed_codes = []
    for i, code in enumerate(etf_codes):
        if i > 0:
            time.sleep(REQUEST_INTERVAL_SECONDS)
        etf_name = existing["etfs"][code].get("name", "")  # wantgoo的API不回傳ETF自己的中文名稱，沿用舊資料裡的
        try:
            updated_etfs[code] = {"name": etf_name, "top_holdings": fetch_etf_holdings(code, top_n)}
        except Exception as exc:  # noqa: BLE001 - 單檔失敗不該中斷整批更新
            print(f"[update_active_etf_holdings] {code} 抓取失敗，沿用舊資料：{exc}")
            updated_etfs[code] = existing["etfs"][code]
            failed_codes.append(code)

    result = {
        "_readme": (
            "來源：https://www.wantgoo.com/stock/etf/{ETF代號}/all-constituent-combine-data，"
            "由 update_active_etf_holdings.py 自動更新。用於 Compliance Checker 檢查 "
            "Active Share（主動投資比率）規則：投組前N大持股與『任何一檔』主動型ETF前N大"
            "持股的Active Share都不能低於settings.ACTIVE_SHARE_MINIMUM_RATIO（N見"
            "settings.ACTIVE_ETF_HOLDINGS_TOP_N）。權重會隨時間變動，main.py每天執行時"
            "會自動呼叫這支程式更新，也可以獨立執行：python3 update_active_etf_holdings.py"
        ),
        "as_of_date": date.today().isoformat(),
        "top_n": top_n,
        "etfs": updated_etfs,
    }
    settings.ACTIVE_ETF_HOLDINGS_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"[update_active_etf_holdings] 更新完成：{len(updated_etfs)}檔ETF，"
        f"{len(failed_codes)}檔抓取失敗沿用舊資料"
        + (f"（{failed_codes}）" if failed_codes else "")
    )
    return result


if __name__ == "__main__":
    update_active_etf_holdings()
