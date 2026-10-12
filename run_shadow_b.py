"""
軌道二 B 組 - 跳過 Layer3，只用 Layer2 排序的平行實驗持倉

背景：軌道一（歷史回測）已經驗證完 Layer2 因子跟 Strategist 規則，唯一沒辦法
回測驗證的是 Layer3（AI 總經旗標/法說會判斷）到底有沒有替前瞻表現加分——
這個只能靠真實前瞻天數觀察，不能用歷史資料回測（見對話紀錄：Layer3 的總經
背景文件本身就是為當下這個時間點寫的，套到任意歷史日期都是時代錯置）。

做法：B 組跟真實的 A 組（data/current_portfolio.json）用同一天的市場資料，
但候選名單完全跳過 Layer3，直接用 Layer2 排序前 N 檔（見
agents/selector.py 的 build_layer2_only_selection()），其餘 Strategist /
Allocator / Risk Checker / Compliance Checker 都是同一套邏輯，只有「選股
輸入」這一個變數不同，才是控制變量的公平對照實驗。

B 組是內部實驗，不是正式繳交：
- 資料/日誌/報告書全部導到 data/shadow_b、logs/shadow_b、reports/shadow_b
  （見 config/settings.py 的 SHADOW_B_MODE），不會覆蓋或混到真實資料
- 不會呼叫 utils/submission_tracker.py（官方繳交進度）、warning_log、
  active_share_streak 這些跨天合規追蹤機制——B 組不是正式提交，這些追蹤
  只在 main.py 的 main() 裡，這裡直接呼叫 run_pipeline()，不經過 main()

用法：
    SHADOW_B_MODE=true python3 run_shadow_b.py --date 2026-09-29

第一次跑某個日期之前，如果 data/shadow_b/current_portfolio.json 還不存在，
會自動複製當下真實的 data/current_portfolio.json 當 B 組的起點——兩組從
同一天、同樣的現金/持股出發，之後走不同的選股邏輯，才是公平比較的起點，
不是兩組都從空手開始（那樣比較的是建倉速度，不是選股品質）。
"""

import argparse
import json
import sys
from datetime import date as date_cls

from config import settings

if not settings.SHADOW_B_MODE:
    print(
        "[run_shadow_b.py] 沒有設定 SHADOW_B_MODE=true，拒絕執行——避免不小心寫進真實的 data/ 路徑。\n"
        "正確用法：SHADOW_B_MODE=true python3 run_shadow_b.py --date YYYY-MM-DD",
        file=sys.stderr,
    )
    raise SystemExit(1)

from agents.selector import (  # noqa: E402
    SelectorAgent,
    build_layer2_only_backfill_ranking,
    build_layer2_only_selection,
)
from main import run_pipeline  # noqa: E402
from utils.trading_calendar import is_market_holiday, is_weekend  # noqa: E402

REAL_CURRENT_PORTFOLIO_PATH = settings.PROJECT_ROOT / "data" / "current_portfolio.json"


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="軌道二 B 組（跳過Layer3）每日執行")
    parser.add_argument(
        "--date", default=date_cls.today().isoformat(), help="交易日期，格式 YYYY-MM-DD（預設今天）"
    )
    parser.add_argument("--force-rollover", action="store_true", help="同一天已經回寫過時強制覆蓋重跑")
    parser.add_argument("--allow-non-trading-day", action="store_true", help="允許針對週六/週日/假日執行")
    return parser.parse_args()


def _bootstrap_shadow_portfolio_if_missing() -> None:
    """B組第一次執行時，從真實持倉複製一份當起點，讓A/B在同一天有同樣的
    現金/持股基準，之後才是公平的對照實驗。已經存在就不動（避免蓋掉B組
    自己累積的執行結果）。
    """

    if settings.CURRENT_PORTFOLIO_PATH.exists():
        return
    if not REAL_CURRENT_PORTFOLIO_PATH.exists():
        print(
            f"[run_shadow_b.py] 找不到真實持倉 {REAL_CURRENT_PORTFOLIO_PATH}，"
            "沒有起點可以複製，B組無法初始化。",
            file=sys.stderr,
        )
        raise SystemExit(1)

    real_portfolio = json.loads(REAL_CURRENT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
    settings.CURRENT_PORTFOLIO_PATH.parent.mkdir(parents=True, exist_ok=True)
    bootstrap_snapshot = {
        **real_portfolio,
        "_readme": (
            f"軌道二B組起點快照，{real_portfolio.get('date', '?')} 從真實持倉"
            "（data/current_portfolio.json）複製，之後改用Layer2-only候選名單獨立演進。"
        ),
    }
    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps(bootstrap_snapshot, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"[run_shadow_b.py] B組起點已從真實持倉複製：{settings.CURRENT_PORTFOLIO_PATH}")


def main() -> int:
    args = parse_args()

    if (is_weekend(args.date) or is_market_holiday(args.date)) and not args.allow_non_trading_day:
        print(f"[run_shadow_b.py] {args.date} 不是交易日，不執行（加 --allow-non-trading-day 可強制）。", file=sys.stderr)
        return 1

    _bootstrap_shadow_portfolio_if_missing()

    selector_agent = SelectorAgent(
        selection_loader=build_layer2_only_selection,
        backfill_ranking_loader=build_layer2_only_backfill_ranking,
    )

    try:
        final_state, log_path, report_path, dplan_path = run_pipeline(
            args.date,
            force_rollover=args.force_rollover,
            selector_agent=selector_agent,
            settle_immediately=True,  # 回放已收盤的日子，當場用 T 日均價結算
        )
    except Exception as exc:  # noqa: BLE001 - 入口點統一攔截
        print(f"[run_shadow_b.py] Pipeline 執行失敗：{exc}", file=sys.stderr)
        return 1

    status = final_state.get("final_decision", {}).get("final_decision", {}).get("status", "UNKNOWN")
    print(f"[B組] 日期：{args.date}")
    print(f"[B組] 最終決策：{status}")
    print(f"[B組] 選中 {len(final_state.get('selected_stocks', []))} 檔（來源：Layer2排序，未經Layer3）")
    print(f"[B組] 日誌：{log_path}")
    print(f"[B組] 報告書：{report_path}")
    if final_state.get("errors"):
        print(f"[B組] 執行過程有 {len(final_state['errors'])} 筆錯誤，詳見日誌。")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
