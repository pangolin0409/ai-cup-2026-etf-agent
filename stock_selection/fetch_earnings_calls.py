"""抓富果（blog.fugle.tw）的法說會備忘錄原文，存到 stock_selection/法說文本/

用法：
    python stock_selection/fetch_earnings_calls.py              # 只抓 Layer3 候選池（data/candidate_pool.json）
    python stock_selection/fetch_earnings_calls.py --codes 2330 2317

找文章：網站地圖 sitemap-post-1.xml 列出所有 earnings-call-{代號}-{日期} 文章，每檔取最新一篇；
沒有文章的股票直接跳過（不是錯誤）。robots.txt 允許 /post/，每篇之間停 1 秒，不給網站負擔。

擷取正文：頁面是 Next.js 渲染，<article> 是空的，正文 HTML 放在 RSC 資料（self.__next_f）的
文字區塊（「代號:T長度,」開頭）裡。取 <h>／<p> 最多的那個區塊轉成純文字——是原文，不是
摘要；舊檔（2026-10-14 以前）是 WebFetch 用 AI 整理的摘要，同一天的檔案會被原文覆蓋。

存檔格式跟 Layer3（layer3_stage1.find_earnings_call_memo）與 D-Plan 引用
（layer3_plain_summary.find_transcript）相容：檔名 {代號}_{名稱}_{日期}.txt，第一行「來源：網址」。
"""

import argparse
import html
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from config import settings  # noqa: E402
from utils.data.official_universe import load_official_stock_universe  # noqa: E402

SITEMAP_URL = "https://blog.fugle.tw/sitemap-post-1.xml"
POST_URL_PATTERN = re.compile(r"<loc>(https://blog\.fugle\.tw/post/earnings-call-(\d{4})-(\d{4}-\d{2}-\d{2}))</loc>")
RSC_CHUNK_PATTERN = re.compile(r'self\.__next_f\.push\(\[1,"(.*?)"\]\)', re.S)
RSC_TEXT_BLOCK_PATTERN = re.compile(r"([0-9a-f]+):T([0-9a-f]+),")
TITLE_PATTERN = re.compile(r'"og:title","content":"((?:[^"\\]|\\.)*)"')
REQUEST_HEADERS = {"User-Agent": "Mozilla/5.0 (ai-cup-2026-etf-agent; earnings call research)"}
REQUEST_TIMEOUT_SECONDS = 30
SECONDS_BETWEEN_REQUESTS = 1.0
MIN_BODY_LENGTH = 300  # 太短代表沒抓到正文
STALE_AFTER_DAYS = 365
TAIPEI_TZ = timezone(timedelta(hours=8))


class ArticleExtractionError(Exception):
    """頁面結構變了、抓不到正文。"""


def list_latest_posts() -> dict[str, tuple[str, str]]:
    """網站地圖裡每檔股票最新一篇法說會文章：{代號: (日期, 網址)}。"""

    response = requests.get(SITEMAP_URL, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
    response.raise_for_status()
    latest: dict[str, tuple[str, str]] = {}
    for url, code, date in POST_URL_PATTERN.findall(response.text):
        if code not in latest or date > latest[code][0]:
            latest[code] = (date, url)
    return latest


def _decode_rsc_payload(page_html: str) -> str:
    return "".join(json.loads(f'"{chunk}"') for chunk in RSC_CHUNK_PATTERN.findall(page_html))


def _rsc_text_blocks(payload: str) -> list[str]:
    """RSC 文字區塊：「代號:T長度,」後面接長度（UTF-8 位元組）那麼長的字串。"""

    blocks = []
    for match in RSC_TEXT_BLOCK_PATTERN.finditer(payload):
        byte_length = int(match.group(2), 16)
        candidate = payload[match.end() : match.end() + byte_length]
        blocks.append(candidate.encode("utf-8")[:byte_length].decode("utf-8", errors="ignore"))
    return blocks


def html_to_text(body_html: str) -> str:
    """正文 HTML → 純文字：標題轉成 #，清單轉成「- 」，其餘標籤去掉。"""

    text = re.sub(r"<li>\s*<p>", "<li>", body_html)
    text = re.sub(r"</p>\s*</li>", "</li>", text)
    text = re.sub(r"<h(\d)[^>]*>", lambda m: "\n" + "#" * int(m.group(1)) + " ", text)
    text = re.sub(r"<li[^>]*>", "\n- ", text)
    text = re.sub(r"<(?:br\s*/?|/p|/li|/h\d|/ul|/ol)>", "\n", text)
    text = html.unescape(re.sub(r"<[^>]+>", "", text))
    return "\n".join(line.strip() for line in text.splitlines() if line.strip() and line.strip() != "-")


def extract_article(page_html: str) -> tuple[str, str]:
    """回傳 (標題, 正文純文字)；抓不到正文拋 ArticleExtractionError。"""

    payload = _decode_rsc_payload(page_html)
    blocks = [b for b in _rsc_text_blocks(payload) if "<p" in b or "<h" in b]
    if not blocks:
        raise ArticleExtractionError("找不到正文 HTML 區塊（頁面結構可能改了）")
    body = html_to_text(max(blocks, key=lambda b: b.count("<h") + b.count("<p")))
    if len(body) < MIN_BODY_LENGTH:
        raise ArticleExtractionError(f"正文只有 {len(body)} 字，可能沒抓到")
    title_match = TITLE_PATTERN.search(payload)
    title = json.loads(f'"{title_match.group(1)}"') if title_match else ""
    return title, body


def save_transcript(code: str, name: str, date: str, url: str, title: str, body: str) -> Path:
    fetched_at = datetime.now(TAIPEI_TZ).isoformat(timespec="seconds")
    path = settings.EARNINGS_CALL_TRANSCRIPTS_DIR / f"{code}_{name}_{date}.txt"
    path.write_text(
        f"來源：{url}\n說明：程式從富果文章原文擷取（{fetched_at}），未經改寫\n\n# {title}\n\n{body}\n",
        encoding="utf-8",
    )
    return path


def candidate_pool_codes() -> list[str]:
    pool = json.loads(Path(settings.CANDIDATE_POOL_PATH).read_text(encoding="utf-8"))
    return [stock["code"] for stock in pool["stocks"]]


def main() -> int:
    parser = argparse.ArgumentParser(description="抓富果法說會備忘錄原文")
    parser.add_argument("--codes", nargs="*", help="指定股票代號（預設：Layer3 候選池）")
    args = parser.parse_args()

    codes = args.codes or candidate_pool_codes()
    names = load_official_stock_universe()
    latest_posts = list_latest_posts()
    stale_cutoff = (datetime.now(TAIPEI_TZ) - timedelta(days=STALE_AFTER_DAYS)).date().isoformat()

    saved, missing, failed, stale = [], [], [], []
    for code in codes:
        if code not in latest_posts:
            missing.append(code)
            continue
        date, url = latest_posts[code]
        if date < stale_cutoff:
            stale.append(f"{code} {date}")  # 超過一年的展望對現在幫助不大、可能誤導，不存檔
            continue
        try:
            time.sleep(SECONDS_BETWEEN_REQUESTS)
            response = requests.get(url, headers=REQUEST_HEADERS, timeout=REQUEST_TIMEOUT_SECONDS)
            response.raise_for_status()
            title, body = extract_article(response.text)
        except (requests.RequestException, ArticleExtractionError, ValueError) as exc:
            failed.append(f"{code}（{exc}）")
            continue
        save_transcript(code, names.get(code, {}).get("name", ""), date, url, title, body)
        saved.append(f"{code} {date} {len(body):,}字")

    print(f"候選 {len(codes)} 檔：存檔 {len(saved)}、富果沒有文章 {len(missing)}、太舊不採用 {len(stale)}、失敗 {len(failed)}")
    for line in saved:
        print(f"  ✓ {line}")
    if missing:
        print(f"富果沒有法說會文章（跳過）：{'、'.join(missing)}")
    if failed:
        print(f"⚠️ 失敗：{'；'.join(failed)}")
    if stale:
        print(f"最新一篇已超過 {STALE_AFTER_DAYS} 天，不採用：{'、'.join(stale)}")
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
