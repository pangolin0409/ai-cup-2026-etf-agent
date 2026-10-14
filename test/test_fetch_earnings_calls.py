"""stock_selection/fetch_earnings_calls.py：富果頁面正文擷取（用合成的 RSC 資料，不連網路）。"""

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from stock_selection.fetch_earnings_calls import ArticleExtractionError, extract_article  # noqa: E402

BODY_HTML = (
    "<h3>1. 營運摘要</h3><ul><li><p><strong>2026Q2</strong>：營收 402 億美元，年增 33.7%。</p></li>"
    + "".join(f"<li><p>重點 {i}：AI 需求強勁，先進製程產能滿載，毛利率維持高檔。</p></li>" for i in range(12))
    + "</ul>"
)


def _page(body_html: str) -> str:
    """模擬 Next.js 頁面：正文放在 RSC 文字區塊「代號:T長度,」裡，再 JSON 跳脫塞進 self.__next_f.push。"""

    title_record = '41:{"metadata":[["$","meta","8",{"property":"og:title","content":"【台積電法說會備忘錄】"}]]}\n'
    text_record = f"7d:T{len(body_html.encode('utf-8')):x},{body_html}"
    chunks = [title_record, text_record]
    return "".join(f'<script>self.__next_f.push([1,{json.dumps(chunk, ensure_ascii=False)}])</script>' for chunk in chunks)


def test_extracts_title_and_body_as_plain_text():
    title, body = extract_article(_page(BODY_HTML))
    assert title == "【台積電法說會備忘錄】"
    assert body.startswith("### 1. 營運摘要\n- 2026Q2：營收 402 億美元")
    assert "<" not in body


def test_missing_body_raises():
    """頁面結構改變、抓不到正文時要明確失敗，不能存一份空檔案。"""

    with pytest.raises(ArticleExtractionError):
        extract_article("<html><article></article></html>")
