"""
Prompt 檔案載入

prompts/*.txt 裡面實際上是「變數名稱 = 三引號包住的字串」這種 Python 字串字面值
格式，用正規表達式取出三引號內的內容，不用 exec() 整份檔案（避免不必要的執行風險）。
"""

import re
from functools import lru_cache
from pathlib import Path

_TRIPLE_QUOTED_BLOCK = re.compile(r'"""(.*)"""', re.DOTALL)


@lru_cache(maxsize=None)
def load_prompt_text(file_path: str) -> str:
    """讀取一份 prompts/*.txt，回傳三引號內的 prompt 本文（去頭尾空白）。"""

    content = Path(file_path).read_text(encoding="utf-8")
    match = _TRIPLE_QUOTED_BLOCK.search(content)
    if not match:
        raise ValueError(f"{file_path} 找不到三引號包住的 prompt 內容")
    return match.group(1).strip()
