"""
把一筆資金分給一組股票的演算法：由大到小塞滿，或依配置比例分攤（注水法）。

不做什麼：不決定錢從哪來、該給誰；呼叫端給股票清單與資金。
不變量：每檔加碼後不超過單股上限（或呼叫端給的加碼空間）。
"""

from utils.single_stock_overage import limit_for


def fill_pool_largest_first(allocation: dict, codes: list[str], pool_amount: float) -> tuple[dict, float]:
    """把一筆資金池，依配置%由高到低依序塞給指定的股票清單，頂到上限就換下一檔。

    跟 apply_cash_feedback() 現金太多要加碼那個分支同一套邏輯（見那裡的說明），
    這裡抽出來重用，不用另外發明一套新的分配公式。

    Returns:
        (調整後的allocation, 還剩多少沒塞完的資金池)——剩下的代表這批股票全部
        頂到上限還裝不下，呼叫端可以決定要不要再塞給下一批候選（例如HOLD持倉），
        或乾脆留著當現金。
    """

    adjusted = dict(allocation)
    remaining = pool_amount
    if remaining <= 0 or not codes:
        return adjusted, remaining

    ranking = sorted(codes, key=lambda c: adjusted.get(c, 0.0), reverse=True)
    for code in ranking:
        if remaining <= 0:
            break
        room = max(limit_for(code) - adjusted.get(code, 0.0), 0.0)
        add = min(room, remaining)
        adjusted[code] = adjusted.get(code, 0.0) + add
        remaining -= add
    return adjusted, remaining


def fill_pool_pro_rata(allocation: dict, codes: list[str], pool_amount: float) -> tuple[dict, float]:
    """釋出資金依目前配置比例分給指定股票（#12／#27 ④），頂到單股上限的多出來再分給其他檔。

    跟 fill_pool_largest_first() 同樣的輸入輸出，只換分法：原本由配置最高的先拿到滿，
    10/13–10/14 2882 權重 3%→7%→4%，錢集中在少數幾檔、隔天又減回去。
    分法跟 HOLD 閘門一致（fill_rooms_pro_rata，使用者 10/18 選定依比例）。
    """

    if pool_amount <= 0 or not codes:
        return dict(allocation), pool_amount
    rooms = {code: max(limit_for(code) - allocation.get(code, 0.0), 0.0) for code in codes}
    adjusted = fill_rooms_pro_rata(allocation, rooms, pool_amount)
    distributed = sum(adjusted.values()) - sum(allocation.values())
    return adjusted, max(pool_amount - distributed, 0.0)


MIN_DISTRIBUTABLE_SURPLUS = 1e-9  # 剩下的資金小於此值視為分完，避免浮點雜訊讓迴圈空轉


def fill_rooms_pro_rata(allocation: dict, rooms: dict[str, float], surplus: float) -> dict:
    """依目前配置比例分攤；某檔頂到加碼空間，多的再依比例分給其他還有空間的股票（注水法）。"""

    adjusted = dict(allocation)
    remaining_rooms = dict(rooms)
    remaining = surplus
    while remaining > MIN_DISTRIBUTABLE_SURPLUS:
        open_codes = [code for code, room in remaining_rooms.items() if room > MIN_DISTRIBUTABLE_SURPLUS]
        if not open_codes:
            break
        weight_by_code = {code: adjusted.get(code, 0.0) for code in open_codes}
        total_weight = sum(weight_by_code.values())
        if total_weight <= 0:
            weight_by_code = {code: 1.0 for code in open_codes}  # 全部是 0% 時改均分，避免除以 0
            total_weight = float(len(open_codes))
        distributed_this_round = 0.0
        for code in open_codes:
            share_of_surplus = remaining * weight_by_code[code] / total_weight
            add = min(share_of_surplus, remaining_rooms[code])
            adjusted[code] = adjusted.get(code, 0.0) + add
            remaining_rooms[code] -= add
            distributed_this_round += add
        remaining -= distributed_this_round
    return adjusted
