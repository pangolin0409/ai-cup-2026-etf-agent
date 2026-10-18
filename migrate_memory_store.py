"""
一次性搬遷（ADR-0012，#26）：把舊的跨天記憶搬進 memory_store.json。

來源（都在 settings 的 _DATA_DIR_ACTIVE，TEST_MODE=true 時是 data/test/）：
- current_portfolio.json 持股裡的 position_tag／breakout_seen
- reentry_cooldown_tracker.json、single_stock_overage_tracker.json、
  active_share_streak.json、macro_risk_off_state.json

舊檔原樣搬進 legacy_memory_backup/ 封存，不刪除；持倉檔改寫成不含標籤的版本前也先備份。
搬完逐欄比對：轉回舊格式要跟舊檔讀到的內容完全一樣，不一樣就不寫檔。

用法：
    TEST_MODE=true python3 migrate_memory_store.py           # 只預覽
    TEST_MODE=true python3 migrate_memory_store.py --apply   # 真的寫入
"""

import argparse
import json
import shutil
import sys
from pathlib import Path

from config import settings
from utils.memory_store import (
    attach_position_memory,
    empty_memory,
    load_memory_store,
    memory_to_pipeline_inputs,
    save_memory_store,
    split_position_memory,
)

LEGACY_FILENAMES = {
    "reentry_cooldown_tracker": "reentry_cooldown_tracker.json",
    "overage_tracker": "single_stock_overage_tracker.json",
    "active_share_streak": "active_share_streak.json",
    "risk_off_state": "macro_risk_off_state.json",
}
LEGACY_DEFAULTS = {
    "reentry_cooldown_tracker": {},
    "overage_tracker": {},
    "active_share_streak": {"consecutive_fail_days": 0, "last_date": None},
    "risk_off_state": {"active": False, "hold_days_remaining": 0},
}
BACKUP_DIRNAME = "legacy_memory_backup"


def read_legacy(data_dir: Path) -> dict:
    legacy = {}
    for key, filename in LEGACY_FILENAMES.items():
        path = data_dir / filename
        legacy[key] = json.loads(path.read_text(encoding="utf-8")) if path.exists() else LEGACY_DEFAULTS[key]
    return legacy


def build_memory_from_legacy(portfolio: dict, legacy: dict) -> dict:
    memory = empty_memory()
    _, position_memory = split_position_memory(portfolio.get("holdings", {}))
    stocks: dict = {code: dict(fields) for code, fields in position_memory.items() if fields}
    for code, sold_out_on in legacy["reentry_cooldown_tracker"].items():
        stocks.setdefault(code, {})["sold_out_on"] = sold_out_on
    for code, entry in legacy["overage_tracker"].items():
        stocks.setdefault(code, {})["over_limit_since"] = entry["over_since"]
    memory["stocks"] = {code: stocks[code] for code in sorted(stocks)}
    memory["portfolio"]["active_share_streak"] = legacy["active_share_streak"]
    memory["market"]["semiconductor_risk_off"] = legacy["risk_off_state"]
    memory["as_of"] = portfolio["date"]
    return memory


def find_mismatches(memory: dict, portfolio: dict, legacy: dict) -> list[str]:
    """搬遷後的記憶轉回舊格式（不套開賽過濾，比的是原始內容），要跟舊檔一模一樣。"""

    mismatches = []
    stocks = memory["stocks"]
    restored = {
        "reentry_cooldown_tracker": {code: e["sold_out_on"] for code, e in stocks.items() if "sold_out_on" in e},
        "overage_tracker": {code: {"over_since": e["over_limit_since"]} for code, e in stocks.items() if "over_limit_since" in e},
        "active_share_streak": memory["portfolio"]["active_share_streak"],
        "risk_off_state": memory["market"]["semiconductor_risk_off"],
    }
    for key, value in restored.items():
        if value != legacy[key]:
            mismatches.append(f"{key}：舊 {legacy[key]}，新 {value}")
    holdings = portfolio.get("holdings", {})
    plain_holdings, _ = split_position_memory(holdings)
    if attach_position_memory(plain_holdings, memory) != holdings:
        mismatches.append("持股倉位標籤補回後跟原持倉檔不一致")
    return mismatches


def apply_migration(data_dir: Path, memory: dict, portfolio: dict) -> Path:
    backup_dir = data_dir / BACKUP_DIRNAME
    backup_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(settings.CURRENT_PORTFOLIO_PATH, backup_dir / "current_portfolio.json")
    save_memory_store(memory)
    plain_holdings, _ = split_position_memory(portfolio.get("holdings", {}))
    settings.CURRENT_PORTFOLIO_PATH.write_text(
        json.dumps({**portfolio, "holdings": plain_holdings}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    for filename in LEGACY_FILENAMES.values():
        if (data_dir / filename).exists():
            shutil.move(str(data_dir / filename), str(backup_dir / filename))
    return backup_dir


def main() -> int:
    parser = argparse.ArgumentParser(description="舊的跨天記憶搬進 memory_store.json（ADR-0012）")
    parser.add_argument("--apply", action="store_true", help="真的寫入；不加只預覽")
    args = parser.parse_args()

    data_dir = settings.MEMORY_STORE_PATH.parent
    if settings.MEMORY_STORE_PATH.exists():
        print(f"{settings.MEMORY_STORE_PATH} 已存在，不重複搬遷。", file=sys.stderr)
        return 1

    portfolio = json.loads(settings.CURRENT_PORTFOLIO_PATH.read_text(encoding="utf-8"))
    legacy = read_legacy(data_dir)
    memory = build_memory_from_legacy(portfolio, legacy)
    mismatches = find_mismatches(memory, portfolio, legacy)

    print(f"資料夾：{data_dir}")
    print(json.dumps(memory, ensure_ascii=False, indent=2))
    print("Agent 會讀到的舊格式（已套開賽過濾）：")
    print(json.dumps(memory_to_pipeline_inputs(memory), ensure_ascii=False, indent=2))
    if mismatches:
        print("比對不一致，不寫檔：", *mismatches, sep="\n- ", file=sys.stderr)
        return 1
    print("比對：新舊內容完全一致。")

    if not args.apply:
        print("（預覽模式，加 --apply 才寫入）")
        return 0
    backup_dir = apply_migration(data_dir, memory, portfolio)
    assert load_memory_store() == memory
    print(f"已寫入 {settings.MEMORY_STORE_PATH}，舊檔封存在 {backup_dir}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
