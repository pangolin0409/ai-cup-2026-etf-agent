"""官方持股：賣出股數的上限（D-Plan 撰寫指南 §⑥：賣出股數不得超過實際持有股數）。

v4.3 起主辦方提供資料包（DataPack），holdings[].shares 就是系統結算後的庫存，
也是賣出上限。settle.py 匯入資料包時會存檔一份（utils/data/datapack.py），這裡讀
trade_date 對應的那份。

查不到資料包（練習模式還沒產生、正式模式還沒匯入）回傳 None，呼叫端
（utils/dplan/validation.py validate_dplan）退回用自己的帳本當上限。
"""

from utils.data.datapack import load_archived_datapack, tradable_shares


def fetch_official_holdings(date: str) -> dict | None:
    """讀 trade_date＝date 的資料包庫存，回傳 {code: shares} 或 None（沒有資料包）。

    Args:
        date: 要寫 D-Plan 的交易日（也就是資料包的 trade_date），格式 YYYY-MM-DD。
    """

    pack = load_archived_datapack(date)
    if pack is None or pack.get("holdings") is None:
        return None
    return tradable_shares(pack)
