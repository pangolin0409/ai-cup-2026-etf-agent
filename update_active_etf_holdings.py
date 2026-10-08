"""
更新主動型ETF持股資料（Active Share合規檢查用，見 config/settings.py 的
ACTIVE_SHARE_MINIMUM_RATIO 說明）。

背景：原本 data/active_etf_top10_holdings.json 是 2026-09-19 從
etfcompass.ai、Yahoo Finance 人工抓的一次性快照，沒有自動更新機制，而且
每檔ETF只抓了前10大持股——2026-10-07官方把比較範圍從前10大改成前15大後，
這份舊資料不夠用了。第一版改用wantgoo.com的ETF成分股API，但那個端點要
逐檔打（30次請求）、對預設User-Agent會擋、而且約有三分之二的請求會隨機
400（同一檔這次失敗下次又成功，比較像暫時性限流，不是認證或簽章問題），
2026-10-08改用更簡單可靠的來源。

資料來源：https://act-etf.fundmeow.com/data.json（整合儀表板資料，公開
不需認證，單次請求即可拿到全部ETF），裡面`etf_holdings[日期][ETF代號]`
直接給每一天每檔ETF完整持股清單+weight_pct，不用像wantgoo那樣自己拿
股數換算權重。保留近5個交易日的滾動歷史——對某幾檔ETF（實測是美股/海外
持股為主的那幾檔：00402A、00409A、00983A等），當天資料常常晚一天才發布，
這裡對每一檔都由新到舊找「最近一個有資料的日期」，不是今天沒資料就整個
放棄，也不用退回我們自己可能已經放了好幾週的舊快取。

每檔ETF的`last_updated`記錄「這次實際用的是哪一天的持股資料」，跟整個
檔案的`generated_at`（這支程式這次執行的時間）分開——避免像舊版那樣，
即使某幾檔抓失敗沿用舊資料，檔案表面上看起來還是「今天剛更新」，掩蓋了
真正的資料新鮮度。

用法：
    python3 update_active_etf_holdings.py          # 獨立執行，更新所有ETF
main.py 每天執行時也會自動呼叫 update_active_etf_holdings()，失敗時（網路
問題、網站改版）會印警告並沿用舊資料，不會讓當天的pipeline整個掛掉。
"""

import json
from datetime import date

import requests

from config import settings

FUNDMEOW_DATA_URL = "https://act-etf.fundmeow.com/data.json"


def fetch_fundmeow_holdings(top_n: int) -> dict[str, dict]:
    """抓fundmeow整合儀表板資料，回傳
    {ETF代碼: {"top_holdings": {股票代碼: 權重小數}, "data_date": "YYYY-MM-DD"}}。

    對每一檔ETF，從fundmeow保留的近幾個交易日裡，由新到舊找第一個有資料的
    日期——先把日期由新到舊排好，之後逐日期掃描時，只在「這檔代碼第一次
    出現」時寫入結果，自然就是「這檔ETF目前最新可用」的那一天，不用額外
    判斷邏輯。
    """

    response = requests.get(FUNDMEOW_DATA_URL, timeout=30)
    response.raise_for_status()
    etf_holdings_by_date = response.json()["etf_holdings"]

    result: dict[str, dict] = {}
    for data_date in sorted(etf_holdings_by_date, reverse=True):
        for etf_code, holdings_list in etf_holdings_by_date[data_date].items():
            if etf_code in result:
                continue  # 已經有更新日期的資料了，不能被更舊的日期覆蓋
            ranked = sorted(holdings_list, key=lambda h: h["rank"])[:top_n]
            result[etf_code] = {
                "top_holdings": {h["code"]: round(h["weight_pct"] / 100, 4) for h in ranked},
                "data_date": data_date,
            }
    return result


def update_active_etf_holdings(top_n: int = settings.ACTIVE_ETF_HOLDINGS_TOP_N) -> dict:
    """重新抓現有清單裡每一檔主動型ETF的前top_n大持股，寫回
    settings.ACTIVE_ETF_HOLDINGS_PATH。

    沿用現有檔案裡已經有的ETF代號清單（不會自動發現新上市的主動型ETF，
    清單本身要人工維護）——這支程式只負責「重新抓持股內容」，不負責「決定
    要追蹤哪些ETF」。fundmeow整體抓取失敗、或單檔在fundmeow查無資料時，
    沿用那一檔原本的舊資料（含原本的last_updated日期，不蓋成今天），不
    中斷整批更新。
    """

    existing = json.loads(settings.ACTIVE_ETF_HOLDINGS_PATH.read_text(encoding="utf-8"))
    etf_codes = sorted(existing["etfs"].keys())
    fallback_last_updated = existing.get("as_of_date", "未知")  # 舊版檔案只有一個全域日期，當第一次migrate的退回值

    try:
        fundmeow_holdings = fetch_fundmeow_holdings(top_n)
    except Exception as exc:  # noqa: BLE001 - 整體抓取失敗不該讓更新程式掛掉
        print(f"[update_active_etf_holdings] fundmeow整體抓取失敗，全部沿用舊資料：{exc}")
        fundmeow_holdings = {}

    updated_etfs = {}
    stale_codes = []
    for code in etf_codes:
        etf_name = existing["etfs"][code].get("name", "")  # fundmeow給的是股票名稱，不是ETF自己的中文名稱，沿用舊資料裡的
        if code in fundmeow_holdings:
            updated_etfs[code] = {
                "name": etf_name,
                "top_holdings": fundmeow_holdings[code]["top_holdings"],
                "last_updated": fundmeow_holdings[code]["data_date"],
            }
        else:
            print(f"[update_active_etf_holdings] {code} fundmeow查無資料，沿用舊資料")
            old_entry = existing["etfs"][code]
            updated_etfs[code] = {
                "name": old_entry.get("name", etf_name),
                "top_holdings": old_entry.get("top_holdings", {}),
                "last_updated": old_entry.get("last_updated", fallback_last_updated),
            }
            stale_codes.append(code)

    result = {
        "_readme": (
            "來源：https://act-etf.fundmeow.com/data.json（整合儀表板資料，公開不需認證），"
            "由 update_active_etf_holdings.py 自動更新。用於 Compliance Checker 檢查 "
            "Active Share（主動投資比率）規則：投組前N大持股與『任何一檔』主動型ETF前N大"
            "持股的Active Share都不能低於settings.ACTIVE_SHARE_MINIMUM_RATIO（N見"
            "settings.ACTIVE_ETF_HOLDINGS_TOP_N）。每一檔ETF的top_holdings底下的"
            "last_updated是「這份持股資料實際對應哪一天」，不是這支程式執行的日期——"
            "fundmeow對某些ETF（美股/海外持股為主的那幾檔）常晚一天發布，抓不到當天"
            "資料時會自動退回前幾天最新可用的，不是今天沒資料就沿用我們自己可能已經放了"
            "好幾週的舊快取。main.py每天執行時會自動呼叫這支程式更新，也可以獨立執行："
            "python3 update_active_etf_holdings.py"
        ),
        "generated_at": date.today().isoformat(),
        "top_n": top_n,
        "etfs": updated_etfs,
    }
    settings.ACTIVE_ETF_HOLDINGS_PATH.write_text(
        json.dumps(result, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(
        f"[update_active_etf_holdings] 更新完成：{len(updated_etfs)}檔ETF，"
        f"{len(stale_codes)}檔fundmeow查無資料沿用舊資料"
        + (f"（{stale_codes}）" if stale_codes else "")
    )
    return result


if __name__ == "__main__":
    update_active_etf_holdings()
