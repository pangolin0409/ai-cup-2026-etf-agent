"""
讀 stock_selection/ 離線選股產出的檔案（Layer2 分數、Layer3 白話總結）。

不做什麼：不跑選股、不改寫內容；檔案不存在回傳空 dict，由呼叫端決定怎麼退回。
上游：Allocator（Layer2 分數當配置權重）、D-Plan（觀察事實、選股背景）。
"""

import csv
import json
from pathlib import Path

from config import settings


def load_layer2_scores() -> dict[str, float]:
    """讀 stock_selection 算好的 Layer2 score_pct（0-100），當基礎配置的權重來源。

    進 Selector 候選名單的股票一定有 Layer2 分數（ADR-0002）。找不到檔案代表選股還沒跑過，
    回傳空 dict，讓 calculate_base_allocation() 退回均分。
    """

    if not settings.LAYER2_CANDIDATES_PATH.exists():
        return {}
    # encoding="utf-8-sig"：這份CSV開頭有UTF-8 BOM，見 stock_selection/run_layer3.py 的說明。
    with open(settings.LAYER2_CANDIDATES_PATH, newline="", encoding="utf-8-sig") as f:
        rows = list(csv.DictReader(f))
    return {row["code"]: float(row["score_pct"]) for row in rows}


def load_plain_summaries(path: Path = None) -> dict[str, dict]:
    """沒有檔案（還沒跑過改寫）回傳空字典，D-Plan 就不寫選股背景，不會出錯。"""

    path = path or settings.LAYER3_PLAIN_SUMMARY_PATH
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}
