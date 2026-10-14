"""Layer3 研判的白話改寫（給 D-Plan 推論的「選股背景」用）

Layer3 Stage1 的 rationale 是 LLM 寫給我們自己看的：有法說會資料的股票內容很好（有證據、
有說明關聯），但夾雜「旗標、命中、候選、陣列」等內部用語，以及「為什麼沒命中」的交代；
沒資料的股票則是「依規則不自創旗標，故旗標陣列皆留空」這類套話。2026-10-14 比對真實資料後
決定：不用程式組句（只列旗標名稱看不出跟這檔的關聯、也挑不出最相關的法說會重點），改成每次
跑完 Layer3 用獨立的提示詞請 LLM 改寫一次、存起來給 D-Plan 每天重複使用。

不改原本 Layer3 的提示詞：那個提示詞同時負責判斷旗標，改了會影響選股結果。

防編造：改寫結果的每個數字都要出現在原文（rationale＋法說會重點）裡、不能有內部用語；
不合格重試，仍不合格就不寫（回傳 None），不拿原文硬塞。
"""

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))  # 直接執行本檔時找得到專案模組

from config import settings  # noqa: E402
from utils.gemini_client import GeminiClient  # noqa: E402

PROMPT_PATH = Path(__file__).resolve().parent / "prompts" / "layer3_plain_summary.txt"
FORBIDDEN_TERMS = ("旗標", "命中", "候選", "陣列", "依規範", "依規則", "背書", "未標記", "Layer", "Stage")
SUMMARY_MIN_LENGTH, SUMMARY_MAX_LENGTH = 40, 260
RISK_NOTE_MAX_LENGTH = 150
NUMBER_PATTERN = re.compile(r"\d+(?:\.\d+)?")
# 季度標記（Q1～Q4）不是資料數值：原文寫「第一季」、改寫寫「Q1」意思相同，比對數字前先拿掉，
# 不然會被誤判成編造（2026-10-14 陽明實例）
QUARTER_LABEL_PATTERN = re.compile(r"Q[1-4]")
TRANSCRIPT_SOURCE_PREFIX = "來源："
TRANSCRIPT_DATE_PATTERN = re.compile(r"_(\d{4}-\d{2}-\d{2})\.txt$")


def needs_plain_summary(stage1_row: dict) -> bool:
    """有法說會重點或有總經因素的股票才需要；什麼都沒有的，選股背景直接不寫。"""

    return bool(
        stage1_row.get("earnings_call_highlights")
        or stage1_row.get("macro_tailwind_flags")
        or stage1_row.get("macro_risk_flags")
    )


def build_prompt(stage1_row: dict) -> str:
    template = PROMPT_PATH.read_text(encoding="utf-8")
    highlights = stage1_row.get("earnings_call_highlights") or []
    return template.format(
        code=stage1_row["code"],
        name=stage1_row.get("name", ""),
        rationale=stage1_row.get("rationale") or "（無）",
        highlights="\n".join(f"- {h}" for h in highlights) or "（無法說會資料）",
        tailwinds="、".join(stage1_row.get("macro_tailwind_flags") or []) or "無",
        risks="、".join(stage1_row.get("macro_risk_flags") or []) or "無",
    )


def _numbers_in(text: str) -> set[str]:
    return set(NUMBER_PATTERN.findall(text.replace(",", "")))


def validate_plain_summary(result: dict, stage1_row: dict) -> tuple[bool, str]:
    """格式、長度、內部用語、數字都要過；回傳 (是否通過, 不通過原因)。"""

    summary = result.get("summary")
    risk_note = result.get("risk_note")
    if not isinstance(summary, str) or not SUMMARY_MIN_LENGTH <= len(summary) <= SUMMARY_MAX_LENGTH:
        return False, f"summary 必須是 {SUMMARY_MIN_LENGTH}～{SUMMARY_MAX_LENGTH} 字的字串"
    if risk_note is not None and (not isinstance(risk_note, str) or len(risk_note) > RISK_NOTE_MAX_LENGTH):
        return False, f"risk_note 必須是 null 或 {RISK_NOTE_MAX_LENGTH} 字以內的字串"

    written = summary + (risk_note or "")
    used_terms = [term for term in FORBIDDEN_TERMS if term in written]
    if used_terms:
        return False, f"不可以出現內部用語：{used_terms}"

    source_text = (stage1_row.get("rationale") or "") + "".join(stage1_row.get("earnings_call_highlights") or [])
    invented = _numbers_in(QUARTER_LABEL_PATTERN.sub("", written)) - _numbers_in(source_text)
    if invented:
        return False, f"出現原文沒有的數字：{sorted(invented)}，數字必須照抄原文"
    return True, ""


def rewrite_plain_summary(stage1_row: dict, client: GeminiClient | None = None) -> tuple[dict | None, str]:
    """回傳 ({"summary", "risk_note"} 或 None, 來源標記)。None＝改寫失敗，選股背景不寫。"""

    if not needs_plain_summary(stage1_row):
        return None, "no_material"
    client = client or GeminiClient()
    result, source = client.call_with_guardrail(
        build_prompt(stage1_row),
        schema_validator=lambda output: validate_plain_summary(output, stage1_row),
        fallback_fn=lambda: {"summary": None, "risk_note": None},
    )
    if not result.get("summary"):
        return None, source
    return {"summary": result["summary"], "risk_note": result.get("risk_note")}, source


def find_transcript(
    code: str,
    as_of_date: str | None = None,
    file_name: str | None = None,
    transcripts_dir: Path = settings.EARNINGS_CALL_TRANSCRIPTS_DIR,
) -> dict | None:
    """法說會文字稿的出處（第一行「來源：網址」）與日期，D-Plan sources 引用。

    file_name：Layer3 Stage1 實際讀的那份（stage1 結果的 earnings_call_file），有就用它，
    確保引用的跟研判依據是同一份；舊結果沒記錄時，取 as_of_date（含）以前最新的一份。
    """

    candidates = []
    for path in transcripts_dir.glob(f"{code}_*.txt"):
        date_match = TRANSCRIPT_DATE_PATTERN.search(path.name)
        if not date_match or (file_name and path.name != file_name):
            continue
        if as_of_date and date_match.group(1) > as_of_date:
            continue
        first_line = path.read_text(encoding="utf-8").split("\n", 1)[0].strip()
        if first_line.startswith(TRANSCRIPT_SOURCE_PREFIX):
            candidates.append({"date": date_match.group(1), "url": first_line[len(TRANSCRIPT_SOURCE_PREFIX):].strip()})
    return max(candidates, key=lambda c: c["date"]) if candidates else None


def build_plain_summaries(
    stage1_rows: list[dict], client: GeminiClient | None = None, as_of_date: str | None = None
) -> dict[str, dict]:
    """對有資料的股票逐檔改寫，回傳 {代號: 白話總結＋引用需要的原始資料}。改寫失敗的股票不收錄。"""

    client = client or GeminiClient()
    summaries: dict[str, dict] = {}
    for row in stage1_rows:
        rewritten, source = rewrite_plain_summary(row, client)
        if rewritten is None:
            if source != "no_material":
                print(f"[layer3_plain_summary] {row['code']} 改寫未通過檢查（{source[:60]}），選股背景不寫")
            continue
        summaries[row["code"]] = {
            "name": row.get("name", ""),
            "summary": rewritten["summary"],
            "risk_note": rewritten["risk_note"],
            "macro_tailwind_flags": row.get("macro_tailwind_flags") or [],
            "macro_risk_flags": row.get("macro_risk_flags") or [],
            "earnings_call_highlights": row.get("earnings_call_highlights") or [],
            "transcript": find_transcript(row["code"], as_of_date, row.get("earnings_call_file")),
        }
    return summaries


def save_plain_summaries(summaries: dict[str, dict], path: Path = None) -> Path:
    path = path or settings.LAYER3_PLAIN_SUMMARY_PATH
    path.write_text(json.dumps(summaries, ensure_ascii=False, indent=2), encoding="utf-8")
    return path


def load_plain_summaries(path: Path = None) -> dict[str, dict]:
    """沒有檔案（還沒跑過改寫）回傳空字典，D-Plan 就不寫選股背景，不會出錯。"""

    path = path or settings.LAYER3_PLAIN_SUMMARY_PATH
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else {}


def main() -> int:
    parser = argparse.ArgumentParser(description="把 Layer3 Stage1 研判改寫成白話（D-Plan 選股背景用）")
    parser.add_argument("--stage1", default=str(settings.LAYER3_STAGE1_RESULT_PATH), help="Layer3 Stage1 結果檔")
    parser.add_argument("--out", default=str(settings.LAYER3_PLAIN_SUMMARY_PATH), help="輸出檔")
    parser.add_argument(
        "--as-of",
        default=settings.PRACTICE_SELECTION_AS_OF if settings.TEST_MODE else None,
        help="只引用這天（含）以前的法說會文字稿（練習模式預設用 9/21 重建日）",
    )
    args = parser.parse_args()

    stage1_rows = json.loads(Path(args.stage1).read_text(encoding="utf-8"))
    summaries = build_plain_summaries(stage1_rows, as_of_date=args.as_of)
    path = save_plain_summaries(summaries, Path(args.out))
    print(f"完成：{len(stage1_rows)} 檔中 {len(summaries)} 檔有白話總結 → {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
