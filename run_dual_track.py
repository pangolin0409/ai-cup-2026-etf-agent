"""
軌道二 - 乾淨雙軌模擬（2026-09-29）

背景：驗證Layer3（AI總經旗標/法說會判斷）的邊際價值，需要A（完整Layer1-3）
vs B（只到Layer2）兩組平行對照，而且不能帶data leakage——不能拿「今天」的
選股結果往回套用到更早的日期，那樣兩組都會帶著事後諸葛的優勢。

解法：先用 stock_selection/build_layer3_as_of.py 重建「假裝是2026-09-21」
的Layer1→2→3選股（9/21是Layer3賴以判斷的總經展望報告真正發布的日期，法說
會文本也全部早於9/21，這是唯一一個Layer3的輸入本來就合法、不會look-ahead
的重建時間點），把這份9/21的選股結果當兩軌的固定基準，兩組都從9/21當天
100%現金開始，之後每個交易日只重跑Strategist的技術指標判斷（用當天真實的
K/D/MA/布林通道，不是回測模擬），一路跑到比賽正式開始前一週。

A軌道：固定用9/21的 layer3_final_selection（完整Layer1→2→3判斷）
B軌道：固定用9/21的 layer2_ranked 前N檔（跳過Layer3，只有Layer2排序）
兩軌其餘所有邏輯（Strategist/Allocator/Risk Checker/Compliance Checker）
完全相同，只有候選名單的來源不同，才是乾淨的控制變量比較。

用法（每個交易日、兩軌都要各跑一次）：
    python3 run_dual_track.py --track a --date 2026-09-22
    python3 run_dual_track.py --track b --date 2026-09-22

資料/日誌/報告書分別存在 data/dual_a、data/dual_b（及對應的 logs/dual_a、
logs/dual_b、reports/dual_a、reports/dual_b），完全獨立、不會互相覆蓋，也
不會碰到真實的 data/current_portfolio.json。不會呼叫 submission_tracker、
warning_log、active_share_streak 這些官方繳交追蹤機制——這兩軌都是內部
實驗，不是正式提交，直接呼叫 run_pipeline() 而不經過 main.py 的 main()。
"""

import argparse
import csv
import json
import os
import sys
from pathlib import Path

# DUAL_TRACK_SUBDIR 要在 import config.settings 之前設定好（settings.py在
# import當下就讀環境變數），所以先用 argparse 挑出 --track，不牽動任何專案
# 內部模組，才能安全設定完環境變數再繼續 import。
_early_parser = argparse.ArgumentParser(add_help=False)
_early_parser.add_argument("--track", choices=["a", "b"], required=True)
_early_args, _ = _early_parser.parse_known_args()
os.environ["DUAL_TRACK_SUBDIR"] = f"dual_{_early_args.track}"

from config import settings  # noqa: E402

from agents.allocator import AllocatorAgent  # noqa: E402
from agents.selector import SelectorAgent  # noqa: E402
from main import run_pipeline  # noqa: E402
from utils.trading_calendar import is_market_holiday, is_weekend  # noqa: E402

AS_OF_DATE = "2026-09-21"  # 重建基準日，固定寫死——見 stock_selection/build_layer3_as_of.py
BOOTSTRAP_DATE = "2026-09-20"  # 只是bootstrap快照的佔位日期，早AS_OF_DATE一天，
# 不能等於AS_OF_DATE（會被 roll_forward_portfolio() 的重複執行防呆誤判成「9/21已經跑過」）

DUAL_TRACK_OUTPUT_DIR = (
    Path(__file__).resolve().parent / "stock_selection" / "output" / "dual_track"
)
LAYER2_RANKED_CSV_PATH = DUAL_TRACK_OUTPUT_DIR / f"layer2_ranked_{AS_OF_DATE}.csv"
LAYER3_FINAL_SELECTION_PATH = DUAL_TRACK_OUTPUT_DIR / f"layer3_final_selection_{AS_OF_DATE}.json"
LAYER3_STAGE2_PATH = DUAL_TRACK_OUTPUT_DIR / f"layer3_stage2_{AS_OF_DATE}.json"


def _read_layer2_ranked_rows() -> list[dict]:
    with open(LAYER2_RANKED_CSV_PATH, encoding="utf-8-sig") as f:
        return list(csv.DictReader(f))


def load_track_a_selection() -> dict:
    """A軌道：9/21重建出來的完整Layer1→2→3最終選股（裁切後）。"""

    with open(LAYER3_FINAL_SELECTION_PATH, encoding="utf-8") as f:
        data = json.load(f)
    return {"selected_codes": data["selected_codes"]}


def load_track_a_backfill_ranking() -> list[str]:
    """A軌道候補池：9/21 Stage2的完整跨股排序（不是Stage1候選池以外的股票，
    比照正式run_layer3.py的候補設計，只從「已經被Layer3公平評分過」的股票
    裡遞補）。
    """

    with open(LAYER3_STAGE2_PATH, encoding="utf-8") as f:
        stage2 = json.load(f)
    ranked = sorted(stage2["final_ranking"], key=lambda entry: entry["adjusted_priority"])
    return [entry["code"] for entry in ranked]


def load_track_b_selection() -> dict:
    """B軌道：9/21重建出來的Layer2完整排序，前SELECTOR_TARGET_MAX檔，跳過Layer3。"""

    rows = _read_layer2_ranked_rows()
    return {"selected_codes": [row["code"] for row in rows[: settings.SELECTOR_TARGET_MAX]]}


def load_track_b_backfill_ranking() -> list[str]:
    """B軌道候補池：9/21 Layer2完整排序（全部通過Layer1的股票），不是Layer3的候補池。"""

    return [row["code"] for row in _read_layer2_ranked_rows()]


def load_dual_track_layer2_scores() -> dict[str, float]:
    """兩軌共用：Allocator配置權重要用的Layer2 score_pct，來源是9/21重建的
    layer2_ranked.csv，不是今天真實的 layer2_candidates.csv——不注入這個的
    話，AllocatorAgent 預設的 load_layer2_scores() 只認得「今天真實候選池」
    的股票，這兩軌的候選股大半查不到分數，會被 calculate_layer2_score_weight()
    配0%權重、建不了倉（2026-09-29真實發生過：track a第一天27檔候選只有
    15檔真的分配到股數，見 agents/allocator.py AllocatorAgent.__init__ 的
    說明）。
    """

    rows = _read_layer2_ranked_rows()
    return {row["code"]: float(row["score_pct"]) for row in rows}


def build_dual_track_candidate_pool() -> list[dict]:
    """main.py 的 load_market_data_node() 只會抓「候選池」裡的股票市場數據，
    這兩軌用的候選名單（9/21重建結果）不一定跟今天真實的 data/candidate_pool.json
    一致，直接用真實候選池會漏抓市場數據、讓重建出來的候選股被誤判成
    「查無今日市場數據」而被踢掉。這裡改用9/21 Layer2完整排序（涵蓋所有
    Layer1通過股，是兩軌候選+候補池的超集合）自己組一份候選池，透過
    run_pipeline() 的 candidate_pool_override 參數餵進去。
    """

    rows = _read_layer2_ranked_rows()
    return [{"code": row["code"], "name": row["name"], "sector": row["sector_main"]} for row in rows]


def _bootstrap_portfolio_if_missing(track: str) -> None:
    """兩軌各自從9/21當天100%現金開始，不是複製自真實持倉——這是乾淨的
    控制變量實驗，兩組不該帶著任何既有部位的歷史包袱。
    """

    if settings.CURRENT_PORTFOLIO_PATH.exists():
        return
    settings.CURRENT_PORTFOLIO_PATH.parent.mkdir(parents=True, exist_ok=True)
    snapshot = {
        "_readme": (
            f"軌道二乾淨雙軌實驗起點（track {track}），從 {AS_OF_DATE} 100%現金開始，"
            "選股基準見 stock_selection/build_layer3_as_of.py，見 run_dual_track.py 的說明。"
        ),
        "date": BOOTSTRAP_DATE,
        "account_value": settings.INITIAL_CAPITAL,
        "cash": settings.INITIAL_CAPITAL,
        "holdings": {},
    }
    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps(snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[run_dual_track.py] track {track} 起點已建立（100%現金，{settings.INITIAL_CAPITAL:,.0f}元）：{settings.CURRENT_PORTFOLIO_PATH}")


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="軌道二乾淨雙軌模擬每日執行")
    parser.add_argument("--track", choices=["a", "b"], required=True, help="a=完整Layer1-3，b=只到Layer2")
    parser.add_argument("--date", required=True, help="交易日期，格式 YYYY-MM-DD")
    parser.add_argument("--force-rollover", action="store_true", help="同一天已經回寫過時強制覆蓋重跑")
    parser.add_argument("--allow-non-trading-day", action="store_true", help="允許針對週六/週日/假日執行")
    return parser.parse_args()


def main() -> int:
    args = parse_args()

    if (is_weekend(args.date) or is_market_holiday(args.date)) and not args.allow_non_trading_day:
        print(f"[run_dual_track.py] {args.date} 不是交易日，不執行（加 --allow-non-trading-day 可強制）。", file=sys.stderr)
        return 1

    if not LAYER3_FINAL_SELECTION_PATH.exists() or not LAYER2_RANKED_CSV_PATH.exists():
        print(
            f"[run_dual_track.py] 找不到 {AS_OF_DATE} 的重建結果，請先跑："
            f"python3 stock_selection/build_layer3_as_of.py --date {AS_OF_DATE}",
            file=sys.stderr,
        )
        return 1

    _bootstrap_portfolio_if_missing(args.track)

    if args.track == "a":
        selector_agent = SelectorAgent(
            selection_loader=load_track_a_selection, backfill_ranking_loader=load_track_a_backfill_ranking
        )
    else:
        selector_agent = SelectorAgent(
            selection_loader=load_track_b_selection, backfill_ranking_loader=load_track_b_backfill_ranking
        )

    candidate_pool = build_dual_track_candidate_pool()
    allocator_agent = AllocatorAgent(layer2_scores_loader=load_dual_track_layer2_scores)

    try:
        final_state, log_path, report_path, dplan_path = run_pipeline(
            args.date,
            force_rollover=args.force_rollover,
            selector_agent=selector_agent,
            settle_immediately=True,  # 回放已收盤的日子，當場用 T 日均價結算
            allocator_agent=allocator_agent,
            candidate_pool_override=candidate_pool,
        )
    except Exception as exc:  # noqa: BLE001 - 入口點統一攔截
        print(f"[run_dual_track.py] track {args.track} Pipeline 執行失敗：{exc}", file=sys.stderr)
        return 1

    status = final_state.get("final_decision", {}).get("final_decision", {}).get("status", "UNKNOWN")
    account_value = final_state.get("account_value")
    print(f"[track {args.track}] 日期：{args.date}")
    print(f"[track {args.track}] 最終決策：{status}")
    print(f"[track {args.track}] 選中 {len(final_state.get('selected_stocks', []))} 檔")
    print(f"[track {args.track}] 日誌：{log_path}")
    print(f"[track {args.track}] 報告書：{report_path}")
    if final_state.get("errors"):
        print(f"[track {args.track}] 執行過程有 {len(final_state['errors'])} 筆錯誤，詳見日誌。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
