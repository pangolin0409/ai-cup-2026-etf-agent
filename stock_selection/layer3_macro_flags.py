"""
Layer3 總經旗標的「確定性候選比對」

總經背景的完整文字（風險/背書描述、判斷提示）放在
`總經背景_Layer3提示區塊.txt`，給 AI 讀；這裡另外維護一份**結構化**的
「旗標 x 適用產業」對照表，純程式碼比對，不靠 AI 自己從整份總經背景裡
現判斷「這檔股票該套用哪些旗標」。

分工：這裡只決定「這檔股票有哪些旗標*候選*要驗證」（例如：航運業→候選
中東油價旗標），真正「命不命中」還是要靠 Stage1 的 AI 讀法說會內容確認——
產業別只能告訴我們「可能有關」，不能告訴我們「這家公司的法說會有沒有真的
提到」。

維護提醒：這裡的 flag_id / label 要跟 `總經背景_Layer3提示區塊.txt` 裡的
旗標描述對應一致，改動其中一邊要記得檢查另一邊沒有跟著過期。
"""

RISK = "risk"
TAILWIND = "tailwind"

# 官方產業別字串照抄 official_doc/stock_150_list.csv 的 sector_main 欄位，
# 不能自己縮寫或改寫，比對用的是完全相等。
SHIPPING_SECTORS = {"航運業"}  # 陽明、華航皆歸在此類（官方分類沒有獨立的航空業）
AI_SUPPLY_CHAIN_SECTORS = {"半導體業", "電腦週邊業", "電子零組件"}

MACRO_FLAGS = [
    {
        "flag_id": "hormuz_oil_risk",
        "category": RISK,
        "label": "中東地緣政治/荷姆茲海峽風險＋高油價",
        "applicable_sectors": SHIPPING_SECTORS,
    },
    {
        "flag_id": "fed_rate_high_debt_risk",
        "category": RISK,
        "label": "Fed升息＋長端利率維持高檔",
        "applicable_sectors": AI_SUPPLY_CHAIN_SECTORS,
    },
    {
        "flag_id": "ai_capex_debt_risk",
        "category": RISK,
        "label": "科技巨頭AI融資債務壓力（中長期觀察項）",
        "applicable_sectors": AI_SUPPLY_CHAIN_SECTORS,
    },
    {
        "flag_id": "ai_server_ramp_tailwind",
        "category": TAILWIND,
        "label": "AI伺服器新世代放量出貨",
        "applicable_sectors": AI_SUPPLY_CHAIN_SECTORS,
    },
    {
        "flag_id": "csp_capacity_shortage_tailwind",
        "category": TAILWIND,
        "label": "CSP算力供不應求格局不變",
        "applicable_sectors": AI_SUPPLY_CHAIN_SECTORS,
    },
    {
        "flag_id": "tw_kr_chain_upgrade_tailwind",
        "category": TAILWIND,
        "label": "台韓供應鏈獲利上修動能領先全球",
        "applicable_sectors": AI_SUPPLY_CHAIN_SECTORS,
    },
]


def match_candidate_flags(sector_main: str) -> dict:
    """依產業別找出候選旗標，不代表命中，只是縮小 Stage1 的AI要驗證的範圍。

    Returns:
        {"risk_flag_candidates": [{"flag_id", "label"}, ...],
         "tailwind_flag_candidates": [{"flag_id", "label"}, ...]}
        沒有任何候選旗標時兩個陣列都會是空的（例如金融保險、電信、油電燃氣、
        塑膠工業這些目前總經摘要沒有討論到的產業，這是正常情況，不是缺陷）。
    """

    risk_candidates = []
    tailwind_candidates = []
    for flag in MACRO_FLAGS:
        if sector_main not in flag["applicable_sectors"]:
            continue
        entry = {"flag_id": flag["flag_id"], "label": flag["label"]}
        if flag["category"] == RISK:
            risk_candidates.append(entry)
        else:
            tailwind_candidates.append(entry)

    return {
        "risk_flag_candidates": risk_candidates,
        "tailwind_flag_candidates": tailwind_candidates,
    }
