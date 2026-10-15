"""
Compliance Checker Agent - 確保配置方案符合競賽規則，支持反饋調整

原本 6 項檢查完全依照 prompts/compliance_checker.txt 轉譯，2026-09-25 再加上第 7 項
single_stock_overage（見下方說明），現在共 7 項。

檢查 5️⃣（Active Share）已改用真實資料：投組前 N 大持股（N見
settings.ACTIVE_ETF_HOLDINGS_TOP_N），對每一檔目前市面上流通的主動型 ETF
（data/active_etf_holdings.json，由 update_active_etf_holdings.py 每天自動
更新，見該檔案說明）的前 N 大持股，用競賽官方公式算 Active Share =
1/2 × Σ |Wi(投資組合) − Wi(Benchmark)|，只要有任何一檔低於
settings.ACTIVE_SHARE_MINIMUM_RATIO 就判定違規，不是之前那種
「沒資料就跳過」的假通過。

【2026-10-07 主辦方公告（簡訊通知，不是新版比賽辦法檔案；repo 裡的比賽辦法 PDF 與已封存的 docs/archive/Rules.md 仍是舊版「前10大、20%」）】
比較範圍從前10大改成前15大、
門檻從20%改成15%——data/active_etf_holdings.json 原本卡死在人工抓的前10大
沒有更新機制，已經換成每天自動抓取、可以抓到前15大的版本（見
update_active_etf_holdings.py）。

【2026-09-25 補上精確反饋】check_active_share() 違規時，除了 PASS/FAIL，還會
算出「投組前N大」裡跟最差那檔 ETF 重疊最深的幾檔股票（overlap_codes，依該
ETF 的權重由高到低排序）——這些是把 Active Share 拉低最多的元凶：我們的權重
跟 ETF 的權重差距越小，對 Active Share 公式（0.5×Σ|差距|）的貢獻就越小。
build_feedback_to_allocator() 據此組出 active_share_adjustment，指示 Allocator
「優先降低這幾檔的權重（乘以 ACTIVE_SHARE_TRIM_RATIO），不是整個排除」，比
Selector 階段那種「整檔踢掉」的粗略預防措施更精準，也不用犧牲整個部位。

【2026-09-25 新增 single_stock_overage 檢查】比賽辦法第六節第(十三)點註3：單一持股
超過淨值上限（台積電25%、其他10%）時，若是「加碼交易」造成，當日即違規；若是「價格
波動」造成（股價自己漲上去，沒有加碼），有5個交易日寬限期可以自行減碼，第6個交易日
還超標才算違規。這跟既有的 check_single_stock_limit()（檢查Allocator即將送出的目標
權重，因為 enforce_allocation_caps() 一定會卡在上限以內，正常情況下不可能FAIL）是
不同的檢查——single_stock_overage 查的是「目前實際持有部位，按最新收盤價換算的市值
占淨值比例」，這是 enforce_allocation_caps() 管不到的（它只管未來下單目標，不會逼你
賣掉現有部位）。因為寬限期要跨天記憶「哪一檔股票是哪一天開始超標的」，需要一份持久化
的追蹤檔（見 utils/single_stock_overage.py），main.py 在 pipeline 執行完之後統一寫回
硬碟，不在這裡（可能同一天被重跑好幾次）直接寫檔。
"""

from config import settings
from agents.base_agent import BaseAgent
from utils.official_universe import load_official_stock_universe
from utils.single_stock_overage import evaluate_single_stock_overage
from utils.state_manager import PipelineState

PASS = "PASS"
FAIL_WITH_FEEDBACK = "FAIL_WITH_FEEDBACK"
FAIL_BUT_PROCEED = "FAIL_BUT_PROCEED"
CRITICAL_FAILURE = "CRITICAL_FAILURE"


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


def check_stock_range(allocation_plan: dict, official_universe: dict) -> dict:
    """檢查 4️⃣：交易後仍持有的股票都在主辦方公告的 150 檔名單內（比賽辦法：持有非150檔個股記警告）。

    【2026-10-12 修正】原本比對的是 data/candidate_pool.json（Layer3 篩出的 40 檔，
    只是 150 檔的子集合），而且連今天要賣光的股票也算進去——Layer3 名單一更新，
    還在 150 檔內、只是掉出候選池的舊持股，賣出當天就被誤判成「持有非150檔」，
    除了誤記警告，反饋還會逼 Allocator 把它們全部剔除，練習帳本 10/12 因此
    現金衝到 31.6%。現在只看 target_shares > 0 的股票，對照官方 150 檔。
    """

    out_of_range = [
        code
        for code, item in allocation_plan.items()
        if item.get("target_shares", 0) > 0 and code not in official_universe
    ]
    return {
        "all_in_list": not out_of_range,
        "out_of_range_codes": out_of_range,
        "status": "PASS" if not out_of_range else "FAIL",
    }


def _top_n_by_allocation(allocation_plan: dict, n: int = settings.ACTIVE_ETF_HOLDINGS_TOP_N) -> dict[str, float]:
    """回傳配置比例前 N 大的 {股票代碼: final_allocation}。"""

    ranked_codes = sorted(
        allocation_plan, key=lambda c: allocation_plan[c]["final_allocation"], reverse=True
    )[:n]
    return {code: allocation_plan[code]["final_allocation"] for code in ranked_codes}


def _calculate_active_share(portfolio_top_n: dict[str, float], etf_top_n: dict[str, float]) -> float:
    """Active Share = 1/2 × Σ |Wi(投資組合) − Wi(Benchmark)|（競賽官方公式）。

    算在兩邊前N大持股的聯集上，只有一邊有的股票視對方權重為 0。
    權重用「占整個投組/整支基金的實際比例」，不做重新正規化 —— 因為我們只有
    前N大這個子集的資料（不是完整持股），"1 - Σ min(...)" 這個常見捷徑公式
    只有在雙方權重各自加總到 1 時才等於這個標準公式，這裡不成立，
    所以直接照公式字面算絕對值差，不能抄捷徑。

    越接近 0 代表跟該 ETF 前N大持股越像（越不主動）；越接近 1 代表差異越大。
    """

    all_codes = set(portfolio_top_n) | set(etf_top_n)
    weight_difference_sum = sum(
        abs(portfolio_top_n.get(c, 0.0) - etf_top_n.get(c, 0.0)) for c in all_codes
    )
    return round(0.5 * weight_difference_sum, 4)


def check_active_share(allocation_plan: dict, active_etf_holdings: dict) -> dict:
    """檢查 5️⃣：Active Share（主動投資比率）。

    投組前 N 大持股（N見settings.ACTIVE_ETF_HOLDINGS_TOP_N），跟「每一檔」
    目前市面上流通的主動型 ETF 前 N 大持股相比，Active Share 都不能低於
    settings.ACTIVE_SHARE_MINIMUM_RATIO。只要有任何一檔 ETF 算出來低於門檻，
    就判定違規（見 data/active_etf_holdings.json 的資料來源與更新方式）。
    """

    if not active_etf_holdings:
        return {
            "estimated": "無主動型 ETF 持股資料，無法檢查",
            "status": "FAIL",
            "message": "缺少 active_etf_holdings 資料，Active Share 規則無法驗證，視為未通過",
        }

    portfolio_top_n = _top_n_by_allocation(allocation_plan)

    active_share_by_etf = {
        etf_code: _calculate_active_share(portfolio_top_n, etf_top_n)
        for etf_code, etf_top_n in active_etf_holdings.items()
    }
    worst_etf_code = min(active_share_by_etf, key=active_share_by_etf.get)
    worst_active_share = active_share_by_etf[worst_etf_code]

    status = "PASS" if worst_active_share >= settings.ACTIVE_SHARE_MINIMUM_RATIO else "FAIL"
    result = {
        "estimated": f"最低 Active Share {worst_active_share:.1%}（對比 {worst_etf_code}）",
        "worst_etf_code": worst_etf_code,
        "worst_active_share": worst_active_share,
        "status": status,
    }
    if status == "FAIL":
        worst_etf_top_n = active_etf_holdings[worst_etf_code]
        # 「投組前N大」裡，worst_etf也重壓的那幾檔——這些是我們的權重跟ETF權重
        # 最接近、對 Σ|差距| 貢獻最小的元凶，依 ETF 權重由高到低排，只取前
        # ACTIVE_SHARE_ADJUSTMENT_MAX_STOCKS 檔，避免單輪反饋動太多股票。
        overlap_codes = sorted(
            (code for code in portfolio_top_n if code in worst_etf_top_n),
            key=lambda code: worst_etf_top_n[code],
            reverse=True,
        )[: settings.ACTIVE_SHARE_ADJUSTMENT_MAX_STOCKS]
        result["overlap_codes"] = overlap_codes
        result["message"] = (
            f"投組前{settings.ACTIVE_ETF_HOLDINGS_TOP_N}大持股與主動型ETF {worst_etf_code} 的 Active Share 僅 "
            f"{worst_active_share:.1%}，低於 {settings.ACTIVE_SHARE_MINIMUM_RATIO:.0%} 下限"
        )
    return result


def check_single_stock_overage(
    current_holdings: dict,
    market_data: dict,
    account_value: float,
    allocation_plan: dict,
    overage_tracker: dict,
    date: str,
) -> dict:
    """檢查：目前實際持有部位（不是即將送出的目標權重）是否超過單股上限。

    跟 check_single_stock_limit() 不是同一件事——那個查的是Allocator即將送出的目標
    權重（enforce_allocation_caps() 已經卡過，正常情況下不可能FAIL）；這裡查的是「現有
    部位光靠股價自己漲，就已經超標」這種情況（比賽辦法第六節第(十三)點註3）。加碼造成
    的超標當日即違規；價格波動造成的超標有5個交易日寬限期，寬限期內不算FAIL，只是提醒
    需要主動減碼。
    """

    result = evaluate_single_stock_overage(
        current_holdings, market_data, account_value, allocation_plan, overage_tracker, date
    )
    violating_codes = result["immediate_violations"] + result["expired_violations"]
    status = "FAIL" if violating_codes else "PASS"

    check_result = {
        "status": status,
        "updated_tracker": result["updated_tracker"],
        "immediate_violations": result["immediate_violations"],
        "expired_violations": result["expired_violations"],
        "grace_period_codes": result["grace_period_codes"],
    }
    if status == "FAIL":
        reasons = []
        if result["immediate_violations"]:
            reasons.append(f"{result['immediate_violations']}今日加碼造成超標")
        if result["expired_violations"]:
            reasons.append(f"{result['expired_violations']}股價波動超標已滿5個交易日未調整回來")
        check_result["message"] = "單股超限：" + "；".join(reasons)
    return check_result


def check_trading_restriction(allocation_plan: dict) -> dict:
    """檢查 6️⃣：現股、整股、無槓桿。

    「整股」在台股現股交易的意思是「張」（1000 股），不是任意整數股數——
    之前只檢查 target_shares 是不是整數，437 股這種非 1000 倍數的數字會被誤判
    成合規，但那其實是零股，不是可以下單的整股交易（見 settings.SHARES_PER_LOT、
    Allocator 的 calculate_target_shares()，那裡已經改成只會產生 1000 的倍數）。
    """

    non_whole_lot_codes = [
        code for code, item in allocation_plan.items()
        if item["target_shares"] % settings.SHARES_PER_LOT != 0
    ]
    return {
        "whole_lot_shares": not non_whole_lot_codes,
        "no_leverage": True,
        "status": "PASS" if not non_whole_lot_codes else "FAIL",
    }


def build_feedback_to_allocator(checks: dict) -> dict:
    """依照【檢查邏輯】對照表，把 FAIL 的檢查項轉成給 Allocator 的具體調整指令。"""

    feedback = {}
    stock_count_check = checks["stock_count"]
    if stock_count_check["status"] == "FAIL":
        if stock_count_check["actual"] > settings.SELECTOR_TARGET_MAX:
            excess = stock_count_check["actual"] - settings.SELECTOR_TARGET_MAX
            feedback["stock_count_adjustment"] = {
                "current": stock_count_check["actual"],
                "target": f"{settings.SELECTOR_TARGET_MAX} 或更少",
                "action": f"移除 {excess} 檔配置最低的股票",
            }
        else:
            shortage = settings.SELECTOR_TARGET_MIN - stock_count_check["actual"]
            feedback["stock_count_adjustment"] = {
                "current": stock_count_check["actual"],
                "target": f"{settings.SELECTOR_TARGET_MIN} 或更多",
                "action": f"加入 {shortage} 檔新股票",
            }

    cash_check = checks["cash_ratio"]
    if cash_check["status"] == "FAIL":
        # check_cash_ratio() 沒有下限，這個分支只會是「現金超過 25% 上限」。
        # 目標抓安全水位中點（12.5%），不是卡在 25% 邊界上——整股（張）交易一定
        # 只會無條件捨去，配置比例換算成股數時「零頭」永遠回流到現金，不會反過來
        # 減少現金，所以卡在邊界目標算出來的實際現金比例幾乎一定會超過邊界。
        # 抓中點留緩衝，才扛得住這個無法消除的捨入誤差。
        feedback["cash_adjustment"] = {
            "current": cash_check["actual"],
            "target": settings.CASH_SAFETY_TARGET_MID,
            "action": "減少現金比例（增加投資）",
        }

    single_stock_check = checks["single_stock_limit"]
    if single_stock_check["status"] == "FAIL":
        feedback["single_stock_adjustment"] = {
            "action": "降低超過上限的股票占比到限額以內",
        }

    # 正常流程不會觸發（Selector／Allocator 只會碰官方 150 檔），留著當最後防線：
    # 真的出現名單外的股票時，Allocator 才知道要移除哪幾檔，不會 2 次重試都空轉。
    stock_range_check = checks["stock_range"]
    if stock_range_check["status"] == "FAIL":
        feedback["stock_range_adjustment"] = {
            "out_of_range_codes": stock_range_check["out_of_range_codes"],
            "action": f"移除不在官方150檔名單內的股票：{stock_range_check['out_of_range_codes']}",
        }

    active_share_check = checks["active_share"]
    # "worst_etf_code" 只有在真的算出重疊結果時才存在——active_etf_holdings
    # 整個缺資料時，check_active_share() 會提早回傳「無法檢查」的FAIL，沒有
    # overlap_codes可用，這種情況沒有東西可以精確調整，交給既有的重試/降級
    # 機制處理，不硬生出一個調整指令。
    if active_share_check["status"] == "FAIL" and "worst_etf_code" in active_share_check:
        overlap_codes = active_share_check.get("overlap_codes", [])
        feedback["active_share_adjustment"] = {
            "worst_etf_code": active_share_check["worst_etf_code"],
            "worst_active_share": active_share_check["worst_active_share"],
            "overlap_codes": overlap_codes,
            "action": (
                f"優先降低跟{active_share_check['worst_etf_code']}重疊最深的"
                f"{len(overlap_codes)}檔持股權重（各砍{settings.ACTIVE_SHARE_TRIM_RATIO:.0%}），"
                "不是整個排除"
            ),
        }

    # .get()：只有真的跑過 check_single_stock_overage() 才會有這個 key，手動組的測試
    # fixture（如 COMP-13/COMP-15）沒有這個 key 時，視同沒有這項違規，不要 KeyError。
    overage_check = checks.get("single_stock_overage", {})
    if overage_check.get("status") == "FAIL":
        violating_codes = overage_check.get("immediate_violations", []) + overage_check.get(
            "expired_violations", []
        )
        feedback["single_stock_overage_adjustment"] = {
            "violating_codes": violating_codes,
            "action": (
                f"把{violating_codes}的目標權重砍到上限的{settings.SINGLE_STOCK_OVERAGE_TARGET_RATIO:.0%}"
                "（留安全邊際，不是貼著上限），今天已經超標的部位沒辦法馬上補救，"
                "這個調整是為了讓明天的部位往合規方向靠攏"
            ),
        }

    return feedback


class ComplianceCheckerAgent(BaseAgent):
    name = "compliance_checker"

    def run(self, state: PipelineState) -> dict:
        allocation_plan = state["allocation_plan"]
        active_etf_holdings = state.get("active_etf_holdings", {})
        cash_ratio = state["allocation_summary"].get("cash_ratio", 0.0)

        checks = {
            "stock_count": check_stock_count(allocation_plan),
            "single_stock_limit": check_single_stock_limit(allocation_plan),
            "cash_ratio": check_cash_ratio(cash_ratio),
            "stock_range": check_stock_range(allocation_plan, load_official_stock_universe()),
            "active_share": check_active_share(allocation_plan, active_etf_holdings),
            "trading_restriction": check_trading_restriction(allocation_plan),
            "single_stock_overage": check_single_stock_overage(
                state.get("current_holdings", {}),
                state.get("market_data", {}),
                state.get("account_value", 0.0),
                allocation_plan,
                state.get("overage_tracker", {}),
                state.get("date", ""),
            ),
        }
        # 不管今天合規檢查最終結果是PASS/FAIL/降級放行，寬限期計時器都要往前推進並
        # 記住（例如：今天沒超標的話要清掉舊紀錄；今天新超標要開始計時）——這個追蹤
        # 不是「等到完全合規才更新」的東西，是每天都要照實記錄的獨立狀態。
        overage_tracker = checks["single_stock_overage"]["updated_tracker"]

        critical_violations = [
            f"CRITICAL：現金為負（{cash_ratio:.1%}），取消資格風險"
            for check in [checks["cash_ratio"]]
            if check["status"] == "CRITICAL"
        ]
        violations = [
            check.get("message", f"{name} 檢查未通過")
            for name, check in checks.items()
            if check["status"] == "FAIL"
        ]

        compliance_attempt = state.get("compliance_attempt", 0) + 1
        pending_feedback_source = None
        feedback_history = list(state.get("feedback_history", []))

        if critical_violations:
            compliance_check = {
                "compliance_status": CRITICAL_FAILURE,
                "checks": checks,
                "violations": critical_violations,
                "next_step": "STOP_REQUIRE_RESELECTION",
                "action_required": "立即要求 Selector 重新選股並重做配置",
                "retry_count": compliance_attempt,
            }
        elif not violations:
            compliance_check = {
                "compliance_status": PASS,
                "checks": checks,
                "violations": [],
                "next_step": "PROCEED_TO_META",
                "retry_count": compliance_attempt,
            }
        elif compliance_attempt <= settings.MAX_COMPLIANCE_CHECK_RETRIES:
            feedback_to_allocator = build_feedback_to_allocator(checks)
            compliance_check = {
                "compliance_status": FAIL_WITH_FEEDBACK,
                "checks": checks,
                "violations": violations,
                "feedback_to_allocator": feedback_to_allocator,
                "next_step": "FEEDBACK_TO_ALLOCATOR",
                "retry_count": compliance_attempt,
                "max_retries": settings.MAX_COMPLIANCE_CHECK_RETRIES,
            }
            pending_feedback_source = "compliance"
            feedback_history.append(
                {
                    "iteration": compliance_attempt,
                    "from": "Compliance Checker",
                    "to": "Allocator",
                    "issue": "; ".join(violations),
                    "adjustment": "見 feedback_to_allocator",
                }
            )
        else:
            compliance_check = {
                "compliance_status": FAIL_BUT_PROCEED,
                "checks": checks,
                "violations": violations,
                "warning": "違規無法完全消除，進入 Meta Agent 做最終決策",
                "next_step": "PROCEED_TO_META_WITH_VIOLATION",
                "retry_count": compliance_attempt,
                "max_retries": settings.MAX_COMPLIANCE_CHECK_RETRIES,
            }

        return {
            "compliance_check": compliance_check,
            "compliance_attempt": compliance_attempt,
            "pending_feedback_source": pending_feedback_source,
            "feedback_history": feedback_history,
            "overage_tracker": overage_tracker,
        }
