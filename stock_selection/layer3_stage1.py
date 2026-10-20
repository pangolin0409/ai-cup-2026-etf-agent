"""
Layer3 Stage1 - 單一股票的總經旗標比對 + 法說會重點判斷

每檔候選股各自獨立呼叫一次 LLM，輸入 = 固定總經背景（所有股票共用同一份）
+ 這檔股票的候選旗標（程式先用產業別做確定性篩選，見 layer3_macro_flags）
+ Layer2 量化評分明細 + 法說會全文（沒有就明確註記查無資料，不二次摘要、
不讓AI臆測）。輸出是結構化的旗標標註，不是分數——真正的排序判斷留給
Stage2，這裡只負責「把量化分數看不到的脈絡整理清楚」。
"""

import re
from datetime import date as date_cls, timedelta
import sys
from functools import lru_cache
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # 讓 layer3_macro_flags 可以被 import
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 讓下面能 import 主線 pipeline 的 utils

from layer3_macro_flags import match_candidate_flags  # noqa: E402
from utils.llm.gemini_client import GeminiClient  # noqa: E402
from utils.llm.prompt_loader import load_prompt_text  # noqa: E402

STOCK_SELECTION_DIR = Path(__file__).resolve().parent
MACRO_CONTEXT_PATH = STOCK_SELECTION_DIR / "總經背景_Layer3提示區塊.txt"
EARNINGS_CALL_DIR = STOCK_SELECTION_DIR / "法說文本"
STAGE1_PROMPT_PATH = STOCK_SELECTION_DIR / "prompts" / "layer3_stage1.txt"

# 法說文本檔名格式：{4碼代碼}_{名稱}_{YYYY-MM-DD}.txt，用來排除資料夾裡
# 那份總經展望報告（20260921_玉山銀行_...）誤判成某檔股票的法說會。
_EARNINGS_CALL_FILENAME_PATTERN = re.compile(r"^\d{4}_.+_(\d{4}-\d{2}-\d{2})\.txt$")
# 法說會距離判斷日超過這麼多天就不採用（2026-10-14 使用者決定：超過一年的展望對現在幫助不大、可能誤導）
EARNINGS_CALL_MAX_AGE_DAYS = 365


@lru_cache(maxsize=1)
def load_macro_context() -> str:
    """讀取固定的總經背景區塊（所有股票共用，不用每次重新萃取）。"""

    return MACRO_CONTEXT_PATH.read_text(encoding="utf-8")


def find_earnings_call_memo(code: str, as_of_date: str | None = None) -> Path | None:
    """這檔股票最新一份法說會文本；給 as_of_date 時只看那天（含）以前的，找不到回傳 None。

    【2026-10-14 修正】原本回傳 glob 找到的第一個檔案：同一檔有多份（例如陽明 3/25、9/22）時
    讀到哪份看檔案系統排序，不一定是最新。as_of_date 給「假裝站在某天」的重建用
    （build_layer3_as_of.py），避免讀到那天之後才發布的法說會（偷看未來）。
    """

    reference_date = date_cls.fromisoformat(as_of_date) if as_of_date else date_cls.today()
    oldest_allowed = (reference_date - timedelta(days=EARNINGS_CALL_MAX_AGE_DAYS)).isoformat()
    dated_paths = []
    for path in EARNINGS_CALL_DIR.glob(f"{code}_*.txt"):
        match = _EARNINGS_CALL_FILENAME_PATTERN.match(path.name)
        if match and oldest_allowed <= match.group(1) <= reference_date.isoformat():
            dated_paths.append((match.group(1), path))
    return max(dated_paths)[1] if dated_paths else None


def _format_momentum_block(row: dict) -> str:
    """動能因子（2026-09-28改版）只看5日均量比連續分級，不再有「基礎門檻」
    這個概念（回測證實原本60MA+20天報酬那組AND門檻混進計分反而拖累表現，
    見 layer2_filter.py 的模組說明）。20天報酬還是顯示出來給AI當參考情境，
    只是不影響動能分數本身。

    兩種狀態：
    1. 均量比資料不足 → momentum_reason 非空。
    2. 資料齊全 → 直接顯示分數 + 均量比 + 20天報酬（僅供參考，不影響分數）。
    """

    if row["momentum_reason"]:
        return f"- 動能技術：0分（滿分40）\n  資料不足，原因：{row['momentum_reason']}"

    volume_ratio = f"{float(row['momentum_volume_ratio_5d']):.2f}"
    return_20d_raw = row.get("momentum_return_20d_pct")
    return_20d = f"{float(return_20d_raw):+.2f}%" if return_20d_raw not in (None, "") else "資料不足"
    return (
        f"- 動能技術：{row['momentum_score']}分（滿分40，依5日均量比連續分級）\n"
        f"  5日均量比：{volume_ratio}｜20日報酬率（僅供參考，不計分）：{return_20d}"
    )


def _format_institutional_block(row: dict) -> str:
    if row["institutional_reason"]:
        return f"- 法人籌碼：0分（滿分30）\n  資料不足，原因：{row['institutional_reason']}"

    buy_days = row["institutional_trust_buy_days_5d"]
    ratio = row["institutional_foreign_trust_ratio"]
    return (
        f"- 法人籌碼：{row['institutional_score']}分（滿分30）\n"
        f"  投信近5日買超天數：{buy_days}天｜外資+投信近5日買超佔量比：{float(ratio) * 100:.2f}%"
    )


def _format_revenue_block(row: dict) -> str:
    if row["revenue_acceleration_reason"]:
        return f"- 營收加速度：0分（滿分30）\n  資料不足，原因：{row['revenue_acceleration_reason']}"

    acceleration = float(row["revenue_acceleration_pct"])
    return (
        f"- 營收加速度：{row['revenue_acceleration_score']}分（滿分30）\n"
        f"  加速度（當月YoY－上月YoY）：{acceleration:+.2f}個百分點"
    )


def build_stock_facts_block(row: dict) -> str:
    """把 layer2_result.csv 的一列，轉成人類可讀、AI可解讀的量化評分區塊。"""

    header = (
        f"【股票基本資料】\n"
        f"代碼：{row['code']}｜名稱：{row['name']}｜市場別：{row['market_type']}｜"
        f"產業別：{row['sector_main']}｜Layer2排名：{row['rank']}\n\n"
        f"【Layer2 量化評分】總分 {row['total_score']}／滿分 {row['max_possible_score']}"
        f"（score_pct {row['score_pct']}%）\n"
    )
    return header + "\n".join(
        [_format_momentum_block(row), _format_institutional_block(row), _format_revenue_block(row)]
    )


def build_candidate_flags_block(sector_main: str) -> str:
    """把確定性比對出來的候選旗標，整理成給 AI 看的提示文字。"""

    candidates = match_candidate_flags(sector_main)
    risk_labels = [f["label"] for f in candidates["risk_flag_candidates"]]
    tailwind_labels = [f["label"] for f in candidates["tailwind_flag_candidates"]]
    risk_text = "、".join(risk_labels) if risk_labels else "無"
    tailwind_text = "、".join(tailwind_labels) if tailwind_labels else "無"
    return (
        f"【本股候選總經旗標（僅供驗證參考，不代表已命中，命中與否要看下面的法說會內容）】\n"
        f"風險候選：{risk_text}\n"
        f"背書候選：{tailwind_text}"
    )


def build_earnings_call_block(code: str, as_of_date: str | None = None) -> tuple[str, Path | None]:
    """回傳 (法說會區塊文字, 檔案路徑或None)。查無資料時明確要求AI不要臆測。"""

    memo_path = find_earnings_call_memo(code, as_of_date)
    if memo_path is None:
        return (
            "【法說會重點摘要】\n"
            "查無2026年度法說會資料。請僅依據上方Layer2量化數據與產業歸屬進行總經旗標比對，"
            "不要臆測法說會內容；macro_risk_flags、macro_tailwind_flags、"
            "earnings_call_highlights 皆留空即可。",
            None,
        )
    memo_text = memo_path.read_text(encoding="utf-8")
    return f"【法說會重點摘要】（來源檔案：{memo_path.name}）\n{memo_text}", memo_path


def build_stage1_prompt(row: dict, as_of_date: str | None = None) -> str:
    """組出送給 Gemini 的完整 Stage1 prompt：base prompt + 這檔股票的真實資料。"""

    base_prompt = load_prompt_text(str(STAGE1_PROMPT_PATH))
    macro_context = load_macro_context()
    stock_facts_block = build_stock_facts_block(row)
    candidate_flags_block = build_candidate_flags_block(row["sector_main"])
    earnings_call_block, _ = build_earnings_call_block(row["code"], as_of_date)

    return (
        f"{base_prompt}\n\n"
        "【本次真實輸入資料】\n\n"
        f"{macro_context}\n\n"
        f"{stock_facts_block}\n\n"
        f"{candidate_flags_block}\n\n"
        f"{earnings_call_block}\n\n"
        "請依照上面的判斷原則，針對這一檔股票輸出符合【輸出 JSON】格式的判斷結果。"
    )


def validate_stage1_output(result: dict, code: str) -> tuple[bool, str]:
    if result.get("code") != code:
        return False, f"code 欄位必須是 {code}，收到 {result.get('code')!r}"
    for field in ("macro_risk_flags", "macro_tailwind_flags", "earnings_call_highlights"):
        if not isinstance(result.get(field), list):
            return False, f"{field} 必須是陣列"
    if not isinstance(result.get("rationale"), str) or not result["rationale"].strip():
        return False, "rationale 必須是非空字串"
    return True, ""


def build_stage1_fallback(row: dict) -> dict:
    """LLM 不可用或輸出不合格時的確定性保底：不冒然宣稱命中任何旗標。

    只列出候選旗標供人工/後續步驟參考，macro_risk_flags 等結果欄位一律留空——
    因為旗標命中需要法說會內容佐證，fallback 沒有 AI 去讀法說會，不能裝作
    驗證過。
    """

    candidates = match_candidate_flags(row["sector_main"])
    risk_labels = [f["label"] for f in candidates["risk_flag_candidates"]]
    tailwind_labels = [f["label"] for f in candidates["tailwind_flag_candidates"]]
    return {
        "code": row["code"],
        "name": row["name"],
        "macro_risk_flags": [],
        "macro_tailwind_flags": [],
        "earnings_call_highlights": [],
        "rationale": (
            "LLM不可用或輸出格式不合格，僅依產業別列出候選旗標、未經法說會內容驗證，"
            f"故不判定命中。候選風險旗標：{risk_labels or '無'}；候選背書旗標：{tailwind_labels or '無'}"
        ),
    }


def run_stage1_for_stock(row: dict, gemini_client: GeminiClient, as_of_date: str | None = None) -> dict:
    """對單一股票跑完整 Stage1：組 prompt → 呼叫 LLM（含格式糾正重試）→ 保底。

    Returns:
        Stage1 輸出 dict，多加一個 "source" 欄位（"llm" / "fallback_*"），
        方便追蹤這筆結果是不是真的經過 AI 判斷。
    """

    prompt = build_stage1_prompt(row, as_of_date)
    memo_path = find_earnings_call_memo(row["code"], as_of_date)
    fallback_fn = lambda: build_stage1_fallback(row)  # noqa: E731
    schema_validator = lambda result: validate_stage1_output(result, row["code"])  # noqa: E731

    result, source = gemini_client.call_with_guardrail(prompt, schema_validator, fallback_fn)
    # 記下實際讀的是哪份法說會文本，白話改寫與 D-Plan 引用時對應同一份（不會引用到更新的版本）
    return {**result, "source": source, "earnings_call_file": memo_path.name if memo_path else None}
