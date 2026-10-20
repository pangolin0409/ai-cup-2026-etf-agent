"""TWSE、TPEx 兩個模組共用的錯誤型別與日期常數。"""

ROC_YEAR_OFFSET = 1911  # 民國年 + 1911 = 西元年


class ExchangeFetchError(Exception):
    """交易所端點連不上、或回傳不是 JSON。

    跟「查得到但沒資料」（休市、還沒公布、當天無成交）分開：沒資料回傳空值，
    抓失敗丟這個例外，呼叫端才分得出要降級還是拒絕。
    """
