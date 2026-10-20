"""
Layer3 最終裁切：把 Stage2 排序後的候選名單，裁到官方硬規則的 20-30 檔。

裁切本身是確定性規則，不交給 AI 判斷——Stage1/Stage2 只負責排序與總經旗標，
實際選幾檔、留哪些舊倉，是程式碼決定，理由跟收益率一路的設計一致：AI 管
判斷，程式碼管決策，才能每次重跑都得到一樣的結果。

【2026-09-25 拔掉 Active Share 預防性排除】原本這裡在裁切前會先整檔踢掉跟
主動型 ETF 前十大重疊過高的股票（例如 2330、2454 這種極端共識股），但這個
判斷權責放錯地方——這裡（週更階段）還沒配權重，只能用「有沒有出現在ETF前
十大」這種粗略二元指標，不管候選股本身的基本面/法說會訊號有多強，整檔犧
牲掉。2330、2454 在 Layer2/Layer3 的判斷裡都是零風險旗標、有背書旗標的乾淨
候選，被這個粗略機制擋在外面並不合理。

Active Share 真正的權責現在完全交給 Allocator 配完權重之後：
agents/compliance_checker.py 的 check_active_share() 用官方公式精確驗證，
FAIL 時透過 agents/allocator/feedback.py 的 apply_active_share_feedback() 精確降低
（不是整個排除）跟最差 ETF 重疊最深的持股權重——這個精確反饋迴圈已經用真實
資料驗證過（壓力測試：1輪調整就讓 Active Share 從 29.1% 拉到 49.7%），比這裡
的粗略預防更準，不需要在候選階段就先犧牲掉候選股。
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 讓下面能 import 主線 pipeline 的 config

from config import settings  # noqa: E402


def count_unresolved_risk_flags(stage1_results: list[dict]) -> int:
    """算「命中風險旗標、且沒有任何背書旗標抵銷」的候選股數量。

    這是動態決定「該選幾檔」的輸入：候選池裡這種體質沒被背書抵銷的風險股
    越多，代表這批候選股整體風險越高，該選的檔數就該往下修——但這條規則
    本身是確定性的，不是拿去問 AI「你覺得該選幾檔」，同樣的 Stage1 結果
    永遠算出同一個數字，可以逐步回推。
    """

    return sum(
        1
        for result in stage1_results
        if result["macro_risk_flags"] and not result["macro_tailwind_flags"]
    )


def compute_target_count(
    stage1_results: list[dict],
    target_min: int = settings.SELECTOR_TARGET_MIN,
    target_max: int = settings.SELECTOR_TARGET_MAX,
) -> int:
    """依旗標命中狀況動態算出這次該選幾檔，在 target_min-target_max 之間浮動。

    起點是 target_max（上限），每多一檔「風險旗標命中且無背書抵銷」的候選股
    就往下修 1 檔，最低不會低於 target_min（合規下限，即使風險股再多也不能
    因此跌破官方硬規則的檔數下限）。

    Args:
        stage1_results: 這次候選池全部股票對應的 Stage1 結果（不再有 Active
            Share 預防性排除這一關，見模組說明）。
    """

    unresolved_count = count_unresolved_risk_flags(stage1_results)
    return max(target_min, target_max - unresolved_count)


def select_final_holdings(
    ranked_codes: list[str],
    target_count: int | None = None,
    target_min: int = settings.SELECTOR_TARGET_MIN,
    target_max: int = settings.SELECTOR_TARGET_MAX,
) -> dict:
    """裁到 target_count 檔（沒給就用 target_max）。

    【2026-09-25 拔掉持倉保留的「插隊」邏輯】舊版在這裡會把目前持有、但沒
    排進target_count的股票，用一個迴圈插回selected——這個邏輯有個真實瑕疵：
    名額不夠、要同時插隊好幾檔持股時，是「先插進來的被後插進來的擠掉」，
    純粹看迴圈跑的順序，不是看誰真的比較值得留，被擠掉的也不是候選池裡
    排名最差的那個，是很武斷的判斷。

    真正的解法不是修那個排擠順序，是從根本上讓持股「有公平被評分的機會」：
    目前持有、但沒排進Layer2前40名的股票，只要還有Layer2完整分數（見
    run_layer3.py 的 _load_extra_held_candidates()），就會額外一起送進
    Stage1/Stage2跟其他候選股用同一把尺公平評分、公平排序——所以進到這個
    函數的 ranked_codes，已經是「所有夠格參賽的股票（含符合資格的持股）
    公平排序後」的結果，這裡只需要單純照排名裁切，不用另外插隊。

    真正完全沒有Layer2分數的孤兒持股（例如今天連Layer1基本面篩選都沒過），
    不會出現在ranked_codes裡——這種情況不是Layer3的責任範圍，交給每天的
    Allocator處理（查無Layer2分數會被配置0%，自然出清，見
    agents/allocator/rules.py 的 calculate_layer2_score_weight()）。

    Args:
        ranked_codes: Stage2 排序後的股票代碼清單（最看好排最前面），已經
            公平納入符合資格的目前持股，不再有 Active Share 預防性排除這一
            關，見模組說明。

    Returns:
        {"selected_codes": [...], "summary": "..."}
    """

    if target_count is None:
        target_count = target_max

    selected = list(ranked_codes[:target_count])

    if len(selected) < target_min:
        remaining = [code for code in ranked_codes if code not in selected]
        selected.extend(remaining[: target_min - len(selected)])

    return {
        "selected_codes": selected,
        "summary": (
            f"裁到 {len(selected)} 檔（動態目標 {target_count} 檔，"
            f"官方硬規則範圍 {target_min}-{target_max} 檔）"
        ),
    }
