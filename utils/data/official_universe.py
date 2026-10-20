"""主辦方公告的 150 檔可交易股票名單（official_doc/stock_150_list.csv）。

candidate_pool.json 是我們自己從候選池裡精選出來的子集，理論上一定要是這份
官方名單的子集——但 candidate_pool.json 本身沒有任何跟官方名單對帳的機制，
2026-09-21 才發現裡面混進一檔不在名單內的股票（6805）。這個模組就是補上這個
對帳步驟：load_candidate_pool() 載入候選池時會呼叫這裡做交叉比對，抓到問題就
直接大聲失敗，不要讓壞資料又靜默流到 Selector/Compliance。
"""

import csv

from config import settings


class OfficialUniverseError(Exception):
    """讀取或解析官方 150 檔名單失敗時拋出。"""


def load_official_stock_universe() -> dict[str, dict]:
    """讀 official_doc/stock_150_list.csv，回傳
    {code: {"name": str, "market_type": "上市"|"上櫃", "sector": str}}。

    CSV 欄位：stock_code, stock_name, market_type, sector_main（sector 給儀表板的產業分布用，
    缺欄位時是空字串）。同一代碼若重複出現，後面的
    列會覆蓋前面（名單本身有 1 筆重複，資料以主辦方檔案為準，不在這裡去重複
    報錯，避免每次主辦方名單有小瑕疵就讓 pipeline 掛掉）。
    """

    try:
        with open(settings.OFFICIAL_STOCK_LIST_PATH, encoding="utf-8-sig") as f:
            reader = csv.DictReader(f)
            universe = {
                row["stock_code"].strip(): {
                    "name": row["stock_name"].strip(),
                    "market_type": row["market_type"].strip(),
                    "sector": (row.get("sector_main") or "").strip(),
                }
                for row in reader
                if row.get("stock_code", "").strip()
            }
    except (OSError, KeyError) as exc:
        raise OfficialUniverseError(f"讀取官方股票名單失敗：{exc}") from exc

    if not universe:
        raise OfficialUniverseError("官方股票名單是空的，請確認 official_doc/stock_150_list.csv 內容")
    return universe
